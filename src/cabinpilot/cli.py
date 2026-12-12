"""CLI：M2 的验收入口。

    python -m cabinpilot.cli "把空调调到24度"     # 单轮
    python -m cabinpilot.cli --demo              # 10 轮完整演示（同一 Session）
"""

from __future__ import annotations

import argparse
import asyncio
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
    state = await app.gateway.snapshot()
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


async def _main_async(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    app = create_app(config)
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
            app.gateway.preset(**preset)  # type: ignore[attr-defined]
        out = await _run_once(app, session, utterance, args.quiet)
        if out["error"]:
            ok = False
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            _print_turn(index, utterance, out)

    if args.demo and not args.json:
        vehicle = (await app.gateway.snapshot()).to_dict()
        print(
            "\n🚗 最终车况: "
            f"{vehicle['speed_kmh']:.0f} km/h / {vehicle['gear']} 挡 / "
            f"主驾 {vehicle['ac']['driver']['celsius']:.0f}°C 风量 {vehicle['ac']['driver']['fan']} / "
            f"副驾 {vehicle['ac']['passenger']['celsius']:.0f}°C / "
            f"主驾车窗 {vehicle['windows_open_pct']['driver']}% / "
            f"门锁 {'已锁' if vehicle['doors_locked'] else '未锁'}"
        )
        print(f"🧾 会话: {session.session_id}，trace 在 {config.trace.dir}/")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main_async(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
