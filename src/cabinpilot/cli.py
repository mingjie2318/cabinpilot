"""CLI：M0 的验收入口。

    python -m cabinpilot.cli "现在车里多少度"
    python -m cabinpilot.cli --demo
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

from cabinpilot.app import App, create_app
from cabinpilot.config import Config
from cabinpilot.runtime.events import ConsoleSink, EventStream, JsonlSink

DEMO_UTTERANCES = [
    "现在车里多少度",
    "把空调调到24度",
    "风量调到2档",
]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="cabinpilot", description="CabinPilot 车载 Agent")
    parser.add_argument("utterance", nargs="?", help="单轮用户输入")
    parser.add_argument("--demo", action="store_true", help="跑脚本化演示（无需网络/API key）")
    parser.add_argument("--config", type=Path, default=None, help="配置文件路径")
    parser.add_argument("--quiet", action="store_true", help="不打印 trace，只打印结果")
    return parser.parse_args(argv)


def _make_stream(app: App, run_id: str, quiet: bool) -> EventStream:
    sinks = []
    if app.config.trace.enabled:
        sinks.append(JsonlSink(app.config.trace.dir / f"{run_id}.jsonl"))
    sinks.append(ConsoleSink(quiet=quiet))
    return EventStream(run_id, sinks)


async def _run_once(app: App, utterance: str, quiet: bool) -> dict:
    run_id = f"r-{uuid.uuid4().hex[:8]}"
    stream = _make_stream(app, run_id, quiet)
    result = await app.runtime.run(utterance, stream=stream, run_id=run_id)
    state = await app.gateway.snapshot()
    return {
        "run_id": run_id,
        "utterance": utterance,
        "state": str(result.state),
        "answer": result.answer,
        "tool_results": result.tool_results,
        "budget": result.usage,
        "error": result.error,
        "vehicle": state.to_dict(),
        "trace": str(app.config.trace.dir / f"{run_id}.jsonl"),
    }


async def _main_async(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    app = create_app(config)
    utterances = DEMO_UTTERANCES if args.demo else ([args.utterance] if args.utterance else [])
    if not utterances:
        print('用法: cabinpilot "把空调调到24度"  或  cabinpilot --demo', file=sys.stderr)
        return 2

    ok = True
    for utterance in utterances:
        print(f"\n👤 {utterance}", file=sys.stderr)
        out = await _run_once(app, utterance, args.quiet)
        if out["error"]:
            ok = False
        print(f"\n{json.dumps(out, ensure_ascii=False, indent=2)}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main_async(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
