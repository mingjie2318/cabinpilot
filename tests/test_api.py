from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from cabinpilot.api.bus import EventBus, format_sse
from cabinpilot.api.server import build_web_app, sse_stream
from cabinpilot.config import Config
from cabinpilot.runtime.events import EventStream, EventType


@pytest.fixture
def config(tmp_path: Path) -> Config:
    config = Config.load()
    config.storage.enabled = True
    config.storage.path = tmp_path / "api.db"
    config.trace.enabled = False
    config.runtime.artifacts_dir = tmp_path / "artifacts"
    return config


@pytest.fixture
async def client(config: Config):
    app = build_web_app(config)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_index_serves_hmi(client):
    response = await client.get("/")
    assert response.status_code == 200
    assert "CabinPilot" in response.text
    assert "EventSource" in response.text


async def test_healthz(client):
    assert (await client.get("/healthz")).json() == {"status": "ok"}


async def test_chat_single_turn_updates_vehicle(client):
    response = await client.post("/api/chat", json={"text": "把空调调到24度"})
    body = response.json()

    assert body["state"] == "COMPLETED"
    assert "24" in body["answer"]
    assert body["vehicle"]["ac"]["driver"]["celsius"] == 24.0
    assert body["session_id"]

    state = (await client.get("/api/state")).json()["vehicle"]
    assert state["ac"]["driver"]["celsius"] == 24.0


async def test_confirm_flow_over_http(client):
    """行驶中开窗：第一轮挂起等确认，第二轮「确认」才执行。"""
    await client.post("/api/preset", json={"speed_kmh": 80, "gear": "D"})
    assert (await client.get("/api/state")).json()["vehicle"]["gear"] == "D"

    first = (await client.post("/api/chat", json={"text": "打开车窗"})).json()
    assert first["state"] == "WAITING_CONFIRMATION"
    assert first["pending"]["tool"] == "open_close_window"
    assert first["vehicle"]["windows_open_pct"]["driver"] == 0

    session_id = first["session_id"]
    second = (
        await client.post("/api/chat", json={"text": "确认", "session_id": session_id})
    ).json()
    assert second["state"] == "COMPLETED"
    assert second["vehicle"]["windows_open_pct"]["driver"] == 30


async def test_sessions_are_isolated(client):
    await client.post("/api/preset", json={"speed_kmh": 80, "gear": "D"})
    a = (await client.post("/api/chat", json={"text": "打开车窗"})).json()
    assert a["pending"] is not None

    # 另一个会话说「确认」不应该执行 a 会话的待确认操作
    b = (
        await client.post("/api/chat", json={"text": "确认", "session_id": "s-other"})
    ).json()
    assert b["state"] == "COMPLETED"
    assert b["vehicle"]["windows_open_pct"]["driver"] == 0


async def test_scenarios_and_preset_endpoints(client):
    buttons = (await client.get("/api/scenarios")).json()["buttons"]
    assert any(button["text"] == "我有点冷" for button in buttons)

    out = (await client.post("/api/preset", json={"speed_kmh": 60, "gear": "D"})).json()
    assert out["vehicle"]["speed_kmh"] == 60.0
    assert out["vehicle"]["gear"] == "D"


async def test_runs_and_events_are_queryable(client):
    chat = (await client.post("/api/chat", json={"text": "现在车里多少度"})).json()
    run_id = chat["run_id"]

    runs = (await client.get("/api/runs")).json()["runs"]
    assert any(run["run_id"] == run_id for run in runs)

    payload = (await client.get(f"/api/runs/{run_id}/events")).json()
    types = [event["type"] for event in payload["events"]]
    assert "run_started" in types
    assert "tool_result" in types
    assert "answer" in types
    assert payload["run"]["status"] == "COMPLETED"

    missing = await client.get("/api/runs/r-does-not-exist/events")
    assert missing.status_code == 404


# ---------------------------------------------------------------- 事件总线 / SSE
def test_format_sse_frame():
    event = EventStream("r-1").emit(EventType.ANSWER, text="hi")
    frame = format_sse(event)
    assert frame.startswith("event: answer\ndata: {")
    assert frame.endswith("\n\n")
    assert '"run_id":"r-1"' in frame


def test_bus_drops_for_slow_client_without_blocking():
    bus = EventBus(max_queue=1)
    queue = bus.subscribe()
    bus.publish(EventStream("r-1").emit(EventType.ANSWER, n=1))
    bus.publish(EventStream("r-1").emit(EventType.ANSWER, n=2))  # 队列满 → 丢弃，不抛
    assert queue.qsize() == 1
    bus.unsubscribe(queue)
    assert bus.subscriber_count == 0


async def test_sse_stream_emits_and_unsubscribes():
    bus = EventBus()

    async def is_disconnected() -> bool:
        return False

    generator = sse_stream(bus, is_disconnected, keepalive_s=5)
    reader = asyncio.create_task(anext(generator))
    await asyncio.sleep(0)
    bus.publish(EventStream("r-1").emit(EventType.TOOL_RESULT, tool="set_ac_temperature", ok=True))

    frame = await asyncio.wait_for(reader, timeout=2)
    assert frame.startswith("event: tool_result\n")
    assert "set_ac_temperature" in frame

    await generator.aclose()
    assert bus.subscriber_count == 0


async def test_sse_stream_keepalive():
    bus = EventBus()

    async def is_disconnected() -> bool:
        return False

    generator = sse_stream(bus, is_disconnected, keepalive_s=0.01)
    frame = await asyncio.wait_for(anext(generator), timeout=2)
    assert frame.startswith(": keepalive")
    await generator.aclose()


async def test_chat_publishes_events_to_bus(config: Config):
    """HMI 靠 SSE 看实时 trace：/api/chat 必须把事件发到同一总线。"""
    app = build_web_app(config)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        queue = app.state.api.bus.subscribe()
        await c.post("/api/chat", json={"text": "现在车里多少度"})

    types = []
    while not queue.empty():
        types.append(queue.get_nowait().type)
    assert EventType.TOOL_RESULT in types
    assert EventType.ANSWER in types
    assert EventType.STATE_CHANGED in types
