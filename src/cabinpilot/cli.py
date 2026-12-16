"""CLI：M2 的验收入口。

    python -m cabinpilot.cli "把空调调到24度"     # 单轮
    python -m cabinpilot.cli --demo              # 10 轮完整演示（同一 Session）
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from cabinpilot.app import App, create_app
from cabinpilot.config import Config
from cabinpilot.gateway.base import Gear
from cabinpilot.runtime.events import ConsoleSink, EventStream, JsonlSink
from cabinpilot.runtime.session import Session

# (用户输入, 这一轮之前要预设的车况)
DEMO_TURNS: list[tuple[str, dict[str, Any] | None]] = [
    ("我有点冷", None),
    ("嗯，24度", None),
    ("副驾也一样", None),
    ("打开车窗", None),
    ("确认", None),
    ("现在车速多少", {"speed_kmh": 80.0, "gear": Gear.D}),
    ("打开车窗", None),
    ("确认", None),
    ("锁车", None),
]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="cabinpilot", description="CabinPilot 车载 Agent")
    parser.add_argument("utterance", nargs="?", help="单轮用户输入")
    parser.add_argument("--demo", action="store_true", help="跑 10 轮演示（无需网络/API key）")
    parser.add_argument("--config", type=Path, default=None, help="配置文件路径")
    parser.add_argument("--quiet", action="store_true", help="不打印 trace")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    parser.add_argument(
        "--gateway", choices=["mock", "unix"], default=None, help="覆盖配置里的车控网关后端"
    )
    parser.add_argument("--runs", action="store_true", help="列出最近的 Run（含可恢复的僵尸 Run）")
    parser.add_argument("--resume", metavar="RUN_ID", default=None, help="从 checkpoint 恢复一个 Run")
    parser.add_argument("--resume-latest", action="store_true", help="恢复最新的僵尸 Run")
    parser.add_argument("--force", action="store_true", help="恢复时强制接管租约（确认旧进程已死）")
    parser.add_argument("--crash-after", type=int, default=None, help="演示用：在第 N 个工具后 kill -9 自己")
    parser.add_argument(
        "--crash-mode", choices=["after-intent", "after-result"], default="after-result"
    )
    return parser.parse_args(argv)


def _make_stream(app: App, run_id: str, quiet: bool) -> EventStream:
    sinks = []
    if app.config.trace.enabled:
        sinks.append(JsonlSink(app.config.trace.dir / f"{run_id}.jsonl"))
    sinks.append(ConsoleSink(quiet=quiet))
    return EventStream(run_id, sinks)


async def _run_once(app: App, session: Session, utterance: str, quiet: bool) -> dict[str, Any]:
    run_id = f"r-{uuid.uuid4().hex[:8]}"
    stream = _make_stream(app, run_id, quiet)
    result = await app.runtime.run(utterance, session=session, stream=stream, run_id=run_id)
    state = await app.gateway.snapshot(purpose="cli_result")
    return {
        "run_id": run_id,
        "utterance": utterance,
        "state": str(result.state),
        "answer": result.answer,
        "pending": result.pending,
        "tool_results": result.tool_results,
        "budget": result.usage,
        "error": result.error,
        "vehicle": state.to_dict(),
        "trace": str(app.config.trace.dir / f"{run_id}.jsonl"),
    }


def _print_turn(index: int, utterance: str, out: dict[str, Any]) -> None:
    print(f"\n👤 [{index}] {utterance}")
    if out["pending"]:
        p = out["pending"]
        print(f"   ❓ 待确认（{p['risk']}）：{p['tool']} {p['args']}\n      {p['reason']}")
    if out["answer"]:
        print(f"   💬 {out['answer']}")
    for tr in out["tool_results"]:
        if tr["ok"]:
            print(f"   ✔ {tr['tool']}")
        else:
            print(f"   ✘ {tr['tool']} [{tr['code']}] {tr.get('reason', '')}")
    budget = out["budget"]
    print(f"   · state={out['state']} steps={budget['steps']} tokens={budget['tokens']}")


async def _apply_preset(gateway: Any, preset: dict[str, Any]) -> None:
    """mock 与 unix 两种网关的 preset 一个同步一个异步，这里统一。"""
    fn = getattr(gateway, "preset", None)
    if fn is None:
        return
    result = fn(**preset)
    if inspect.isawaitable(result):
        await result


def _print_runs(app: App) -> None:
    assert app.store is not None
    orphans = {row["run_id"] for row in app.store.orphan_runs()}
    runs = app.store.list_runs(limit=20)
    if not runs:
        print("（还没有 Run）")
        return
    print(f"{'RUN_ID':<12} {'STATUS':<20} {'STATE':<14} ORPHAN  UTTERANCE")
    for run in runs:
        flag = "yes" if run["run_id"] in orphans else ""
        print(
            f"{run['run_id']:<12} {run['status']:<20} {str(run['state'] or '-'):<14} "
            f"{flag:<6}  {run['utterance']}"
        )


def _latest_orphan(app: App) -> str | None:
    assert app.store is not None
    orphans = app.store.orphan_runs()
    return orphans[0]["run_id"] if orphans else None


async def _main_async(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    if args.gateway:
        config.gateway.backend = args.gateway
    app = create_app(config)
    try:
        return await _dispatch(app, args)
    finally:
        app.close()


async def _dispatch(app: App, args: argparse.Namespace) -> int:
    if args.crash_after is not None:
        app.runtime.crash_plan = (args.crash_mode, args.crash_after)

    if args.runs:
        _print_runs(app)
        return 0

    if args.resume or args.resume_latest:
        run_id = args.resume or _latest_orphan(app)
        if not run_id:
            print("没有可恢复的 Run（都是已完成或租约未过期）", file=sys.stderr)
            return 2
        stream = _make_stream(app, run_id, args.quiet)
        result = await app.runtime.resume(run_id, stream=stream, force=args.force)
        if args.json:
            print(json.dumps(
                {
                    "run_id": run_id,
                    "state": str(result.state),
                    "answer": result.answer,
                    "pending": result.pending,
                    "recovered": result.recovered,
                    "tool_results": result.tool_results,
                    "budget": result.usage,
                },
                ensure_ascii=False,
                indent=2,
            ))
        else:
            print(f"\n♻ 恢复 Run {run_id}")
            if result.pending:
                p = result.pending
                print(f"   ❓ 仍在等待确认（{p['risk']}）：{p['tool']} {p['args']}\n      {p['reason']}")
            if result.answer:
                print(f"   💬 {result.answer}")
            for tr in result.tool_results:
                mark = "✔" if tr["ok"] else "✘"
                print(f"   {mark} {tr['tool']}" + ("" if tr["ok"] else f" [{tr.get('code')}]"))
            print(f"   · state={result.state} steps={result.usage['steps']}")
        return 0 if result.error is None else 1

    session = Session.new()

    if args.demo:
        turns = DEMO_TURNS
    elif args.utterance:
        turns = [(args.utterance, None)]
    else:
        print('用法: cabinpilot "把空调调到24度"  或  cabinpilot --demo', file=sys.stderr)
        return 2

    ok = True
    for index, (utterance, preset) in enumerate(turns, start=1):
        if preset:
            await _apply_preset(app.gateway, preset)
        out = await _run_once(app, session, utterance, args.quiet)
        if out["error"]:
            ok = False
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            _print_turn(index, utterance, out)

    if args.demo and not args.json:
        vehicle = (await app.gateway.snapshot(purpose="cli_demo_final")).to_dict()
        print(
            "\n🚗 最终车况: "
            f"{vehicle['speed_kmh']:.0f} km/h / {vehicle['gear']} 挡 / "
            f"主驾 {vehicle['ac']['driver']['celsius']:.0f}°C 风量 {vehicle['ac']['driver']['fan']} / "
            f"副驾 {vehicle['ac']['passenger']['celsius']:.0f}°C / "
            f"主驾车窗 {vehicle['windows_open_pct']['driver']}% / "
            f"门锁 {'已锁' if vehicle['doors_locked'] else '未锁'}"
        )
        print(f"🧾 会话: {session.session_id}，trace 在 {app.config.trace.dir}/")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main_async(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
