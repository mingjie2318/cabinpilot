"""FastAPI + SSE：把 Runtime 暴露给 HMI。

这里**不做业务**：校验、策略、确认、恢复全在 Runtime。
HTTP 层只做三件事：会话表、把 EventStream 扇出成 SSE、把结果/车况/历史读出来。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from cabinpilot.api.bus import ApiState, EventBus, format_sse
from cabinpilot.app import App, create_app
from cabinpilot.config import ROOT, Config
from cabinpilot.runtime.events import EventStream
from cabinpilot.runtime.loop import RunResult
from cabinpilot.runtime.session import Session

WEB_DIR = ROOT / "web"

# HMI 上的场景按钮（演示脚本的快捷方式，不是业务逻辑）
DEMO_BUTTONS: list[dict[str, Any]] = [
    {"label": "① 我有点冷", "text": "我有点冷"},
    {"label": "② 嗯，24度", "text": "嗯，24度"},
    {"label": "③ 副驾也一样", "text": "副驾也一样"},
    {"label": "④ 打开车窗", "text": "打开车窗"},
    {"label": "⑤ 确认", "text": "确认", "primary": True},
    {"label": "⑥ 锁车", "text": "锁车"},
]


class ChatRequest(BaseModel):
    text: str
    session_id: str | None = None


class PresetRequest(BaseModel):
    speed_kmh: float | None = None
    gear: str | None = None
    doors_locked: bool | None = None


# ---------------------------------------------------------------- SSE
async def sse_stream(
    bus: EventBus, is_disconnected, *, keepalive_s: float = 15.0
) -> AsyncIterator[str]:
    queue = bus.subscribe()
    try:
        while True:
            if await is_disconnected():
                break
            try:
                event = await asyncio.wait_for(queue.get(), timeout=keepalive_s)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                continue
            yield format_sse(event)
    finally:
        bus.unsubscribe(queue)


# ---------------------------------------------------------------- 工厂
def build_web_app(
    config: Config | None = None,
    *,
    gateway: Any = None,
    store: Any = None,
) -> FastAPI:
    config = config or Config.load()
    cp_app = create_app(config, gateway=gateway, store=store)

    api = FastAPI(title="CabinPilot", version="0.5.0")
    api.state.cp = cp_app
    api.state.api = ApiState()

    # ---------------- 对话 ----------------
    @api.post("/api/chat")
    async def chat(request: Request, body: ChatRequest) -> dict[str, Any]:
        app: App = request.app.state.cp
        state: ApiState = request.app.state.api

        session_id = body.session_id or f"s-{uuid.uuid4().hex[:8]}"
        session = state.sessions.get(session_id)
        if session is None:
            session = _load_or_new_session(app, session_id)
            state.sessions[session_id] = session

        run_id = f"r-{uuid.uuid4().hex[:8]}"
        async with state.lock_for(session_id):
            stream = EventStream(run_id, [state.bus.sink()])
            result = await app.runtime.run(
                body.text, session=session, stream=stream, run_id=run_id
            )
            snapshot = await app.gateway.snapshot(purpose="api_chat_result")
        return _payload(result, session.session_id, snapshot.to_dict())

    # ---------------- 车况 ----------------
    @api.get("/api/state")
    async def vehicle_state(request: Request) -> dict[str, Any]:
        app: App = request.app.state.cp
        snapshot = await app.gateway.snapshot(purpose="api_state")
        return {"vehicle": snapshot.to_dict()}

    @api.post("/api/preset")
    async def preset(request: Request, body: PresetRequest) -> dict[str, Any]:
        """演示用：设定车速/挡位来触发「行驶中」门控。"""
        app: App = request.app.state.cp
        fields = {key: value for key, value in body.model_dump().items() if value is not None}
        if "gear" in fields:
            from cabinpilot.gateway.base import Gear

            fields["gear"] = Gear(fields["gear"])
        fn = getattr(app.gateway, "preset", None)
        if fn is None:
            raise HTTPException(status_code=400, detail="当前网关不支持 preset")
        outcome = fn(**fields)
        if inspect.isawaitable(outcome):
            await outcome
        snapshot = await app.gateway.snapshot(purpose="api_preset_result")
        return {"vehicle": snapshot.to_dict()}

    # ---------------- 历史 / 回放 ----------------
    @api.get("/api/runs")
    async def runs(request: Request, limit: int = 20) -> dict[str, Any]:
        app: App = request.app.state.cp
        if app.store is None:
            return {"runs": []}
        return {"runs": app.store.list_runs(limit=limit)}

    @api.get("/api/runs/{run_id}/events")
    async def run_events(request: Request, run_id: str) -> dict[str, Any]:
        app: App = request.app.state.cp
        if app.store is None:
            raise HTTPException(status_code=404, detail="未启用持久化")
        run = app.store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"run 不存在: {run_id}")
        return {"run": run, "events": app.store.events_for(run_id)}

    @api.get("/api/scenarios")
    async def scenarios() -> dict[str, Any]:
        return {"buttons": DEMO_BUTTONS}

    # ---------------- 实时事件（SSE） ----------------
    @api.get("/api/events/stream")
    async def events_stream(request: Request) -> StreamingResponse:
        bus: EventBus = request.app.state.api.bus
        return StreamingResponse(
            sse_stream(bus, request.is_disconnected),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @api.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    # ---------------- 前端 ----------------
    @api.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        path = WEB_DIR / "index.html"
        if not path.exists():
            return HTMLResponse("<h1>CabinPilot</h1><p>web/index.html 不存在</p>")
        return HTMLResponse(path.read_text(encoding="utf-8"))

    return api


def _load_or_new_session(app: App, session_id: str) -> Session:
    if app.store is not None:
        try:
            return app.store.load_session(session_id)
        except KeyError:
            pass
    return Session.new(session_id)


def _payload(result: RunResult, session_id: str, vehicle: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": result.run_id,
        "session_id": session_id,
        "state": str(result.state),
        "answer": result.answer,
        "pending": result.pending,
        "tool_results": result.tool_results,
        "budget": result.usage,
        "error": result.error,
        "vehicle": vehicle,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cabinpilot-serve", description="CabinPilot HMI 服务")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--gateway", choices=["mock", "unix"], default=None)
    args = parser.parse_args(argv)

    config = Config.load(args.config)
    if args.gateway:
        config.gateway.backend = args.gateway
    host = args.host or config.server.host
    port = args.port or config.server.port

    import uvicorn

    print(f"CabinPilot HMI: http://{host}:{port}  (gateway={config.gateway.backend}, "
          f"llm={config.llm.provider})")
    uvicorn.run(build_web_app(config), host=host, port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
