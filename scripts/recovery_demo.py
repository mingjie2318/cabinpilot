"""断点恢复的 worker（演示 + 测试共用）。

两个进程、同一个 SQLite：

    python scripts/recovery_demo.py run    --db /tmp/cp.db [--crash-after 1 --crash-mode after-result]
    python scripts/recovery_demo.py resume --db /tmp/cp.db --run-id r-xxxx --force

进程 1 会先打印 `RUN_ID=...`（父进程据此恢复），然后在指定时机 **kill -9 自己**
（不 flush、不清理），模拟断电/被系统杀掉。进程 2 从 checkpoint 继续。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cabinpilot.gateway.base import Gateway  # noqa: E402
from cabinpilot.gateway.client import UnixSocketGateway  # noqa: E402
from cabinpilot.gateway.mock import MockGateway  # noqa: E402
from cabinpilot.llm.base import ToolCall  # noqa: E402
from cabinpilot.llm.mock import PipelineLLM  # noqa: E402
from cabinpilot.runtime.budget import Budget  # noqa: E402
from cabinpilot.runtime.events import ConsoleSink, EventStream  # noqa: E402
from cabinpilot.runtime.loop import AgentRuntime  # noqa: E402
from cabinpilot.runtime.session import Session  # noqa: E402
from cabinpilot.runtime.store import Store  # noqa: E402
from cabinpilot.tools.policy import Policy  # noqa: E402
from cabinpilot.tools.vehicle import build_registry  # noqa: E402

STEPS = [
    ToolCall(id="c1", name="set_ac_temperature", args={"zone": "driver", "celsius": 24}),
    ToolCall(id="c2", name="set_fan_speed", args={"zone": "driver", "level": 2}),
    "主驾已调到 24°C、风量 2 档。",
]


def build(args: argparse.Namespace) -> tuple[AgentRuntime, Store, Gateway]:
    gateway: Gateway = UnixSocketGateway(args.socket) if args.socket else MockGateway()
    store = Store(Path(args.db))
    crash_plan = (
        (args.crash_mode, args.crash_after) if args.crash_after is not None else None
    )
    runtime = AgentRuntime(
        llm=PipelineLLM(STEPS),
        tools=build_registry(),
        gateway=gateway,
        budget=Budget(max_steps=12, max_tokens=32000, wall_clock_s=60),
        policy=Policy(),
        store=store,
        crash_plan=crash_plan,
    )
    return runtime, store, gateway


async def main(args: argparse.Namespace) -> int:
    runtime, store, gateway = build(args)
    try:
        if args.mode == "run":
            session = Session.new()
            store.save_session(session)
            run_id = args.run_id or f"r-{uuid.uuid4().hex[:8]}"
            # 先告诉父进程 Run ID：接下来这个进程可能被 kill -9
            print(f"RUN_ID={run_id}", flush=True)
            result = await runtime.run(
                "把空调调到24度，风量2档",
                session=session,
                stream=EventStream(run_id, [ConsoleSink(quiet=True)]),
                run_id=run_id,
            )
        else:
            run_id = args.run_id
            assert run_id, "resume 需要 --run-id"
            result = await runtime.resume(
                run_id,
                stream=EventStream(run_id, [ConsoleSink(quiet=True)]),
                force=args.force,
            )
    finally:
        if hasattr(gateway, "close"):
            await gateway.close()  # type: ignore[func-returns-value]
        store.close()

    print(
        json.dumps(
            {
                "mode": args.mode,
                "run_id": result.run_id,
                "state": str(result.state),
                "answer": result.answer,
                "recovered": result.recovered,
                "tools": [tr["tool"] for tr in result.tool_results],
            },
            ensure_ascii=False,
        )
    )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["run", "resume"])
    parser.add_argument("--db", default="data/cabinpilot.db")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--socket", default=None, help="走真实 C++ 网关")
    parser.add_argument("--crash-after", type=int, default=None)
    parser.add_argument("--crash-mode", choices=["after-intent", "after-result"], default="after-result")
    parser.add_argument("--force", action="store_true")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(parse_args())))
