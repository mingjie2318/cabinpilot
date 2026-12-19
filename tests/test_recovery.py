from __future__ import annotations

import json
import subprocess
import time
import sys
from pathlib import Path

import pytest

from cabinpilot.gateway.base import Gear, VehicleState
from cabinpilot.gateway.mock import MockGateway
from cabinpilot.llm.base import ModelResponse, ToolCall
from cabinpilot.llm.mock import ScriptedLLM
from cabinpilot.runtime.events import EventStream, MemorySink
from cabinpilot.runtime.loop import AgentRuntime
from cabinpilot.runtime.session import Session
from cabinpilot.runtime.state import RunState
from cabinpilot.runtime.store import Store
from cabinpilot.tools.vehicle import build_registry

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "scripts" / "recovery_demo.py"


def _worker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(WORKER), *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60,
    )


def _run_id_from(stdout: str) -> str:
    for line in stdout.splitlines():
        if line.startswith("RUN_ID="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"worker 没输出 RUN_ID: {stdout!r}")


def _tool_calls(db: Path, run_id: str) -> list[tuple]:
    store = Store(db)
    try:
        return [(row["tool"], row["status"]) for row in store.tool_calls_for(run_id)]
    finally:
        store.close()


@pytest.mark.parametrize("crash_mode", ["after-result", "after-intent"])
def test_kill_9_then_resume_completes_without_duplicates(tmp_path: Path, crash_mode: str):
    """真 kill -9（SIGKILL，无清理）：重启后任务能做完，且副作用不重复。"""
    db = tmp_path / "recovery.db"

    crashed = _worker("run", "--db", str(db), "--crash-after", "1", "--crash-mode", crash_mode)
    assert crashed.returncode == -9, f"应当被 SIGKILL 杀死: {crashed}"
    run_id = _run_id_from(crashed.stdout)

    store = Store(db)
    try:
        run = store.get_run(run_id)
        assert run and run["status"] == "RUNNING", "崩溃后应停在 RUNNING，等恢复接管"
        # 真实租约 TTL 是 120s；把时钟往后拨来模拟「租约已过期」
        assert store.orphan_runs(now=time.time() + 10_000), "租约过期后应被识别为僵尸 Run"
    finally:
        store.close()

    resumed = _worker("resume", "--db", str(db), "--run-id", run_id, "--force")
    assert resumed.returncode == 0, resumed.stderr
    payload = json.loads(resumed.stdout.strip().splitlines()[-1])
    assert payload["state"] == "COMPLETED"
    assert payload["answer"] == "主驾已调到 24°C、风量 2 档。"
    assert payload["recovered"] is True

    # 每个副作用只发生一次（tool_calls 是写前的 intent，重复会撞主键）
    calls = _tool_calls(db, run_id)
    assert calls == [("set_ac_temperature", "OK"), ("set_fan_speed", "OK")]

    store = Store(db)
    try:
        run = store.get_run(run_id)
        assert run["answer"] == "主驾已调到 24°C、风量 2 档。"
        events = store.events_for(run_id)
    finally:
        store.close()

    # 事件流必须连续且不丢：恢复前的事件已落库，恢复后从 max(seq)+1 接着写
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))
    assert any(e["type"] == "recovery_started" for e in events)
    assert any(e["type"] == "run_completed" for e in events)
    assert len([e for e in events if e["type"] == "run_started"]) == 1

    set_ac_results = [
        e for e in events if e["type"] == "tool_result" and e["payload"].get("tool") == "set_ac_temperature"
    ]
    assert len(set_ac_results) == 1, "set_ac 的结果事件只能有一条"

    if crash_mode == "after-intent":
        replays = [e for e in events if e["type"] == "recovery_replay"]
        assert replays, "intent 已落库但没结果：恢复时必须重放并留痕"
        assert replays[0]["payload"]["tool"] == "set_fan_speed"


def test_waiting_confirmation_survives_restart_and_does_not_auto_execute(tmp_path: Path):
    """待确认态必须落库：重启后仍然等人，绝不自动执行。"""
    db = tmp_path / "confirm.db"
    gateway = MockGateway(VehicleState(speed_kmh=80.0, gear=Gear.D))
    llm = ScriptedLLM(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="open_close_window",
                        args={"window": "driver", "action": "open", "percent": 30},
                    )
                ]
            ),
            ModelResponse(text="主驾车窗已打开 30%。"),
        ]
    )
    store = Store(db)
    runtime = AgentRuntime(
        llm=llm, tools=build_registry(), gateway=gateway, store=store, policy=None
    )
    session = Session.new()
    store.save_session(session)
    first = runtime.run  # noqa: F841  —— 让 lint 知道我们用的是下面的 run
    import asyncio

    result = asyncio.run(
        runtime.run("打开车窗", session=session, stream=EventStream("r-1", [MemorySink()]), run_id="r-1")
    )
    assert result.state is RunState.WAITING_CONFIRMATION
    store.close()

    # ---- 模拟「进程重启」：全新的 Store + 从库里读回 Session ----
    store2 = Store(db)
    session2 = store2.load_session(session.session_id)
    assert session2.has_pending, "待确认项必须能从库里读回来"

    runtime2 = AgentRuntime(
        llm=llm, tools=build_registry(), gateway=MockGateway(VehicleState(speed_kmh=80.0, gear=Gear.D)),
        store=store2,
    )
    resumed = asyncio.run(runtime2.resume("r-1", stream=EventStream("r-1", [MemorySink()]), force=True))
    assert resumed.state is RunState.WAITING_CONFIRMATION
    assert resumed.pending and resumed.pending["tool"] == "open_close_window"
    assert runtime2.gateway.audit == [], "恢复不能自动执行待确认操作"

    # 用户确认后才执行，并且是新一轮 Run
    confirmed = asyncio.run(
        runtime2.run(
            "确认",
            session=store2.load_session(session.session_id),
            stream=EventStream("r-2", [MemorySink()]),
            run_id="r-2",
        )
    )
    assert confirmed.state is RunState.COMPLETED
    assert len(runtime2.gateway.audit) == 1
    # 被接管的那一轮不能一直挂在 WAITING_CONFIRMATION
    original = store2.get_run("r-1")
    assert original is not None and original["status"] == "COMPLETED"
    store2.close()


def test_resume_refuses_when_lease_is_alive(tmp_path: Path):
    db = tmp_path / "lease.db"
    store = Store(db, owner="process-a")
    session = Session.new()
    store.save_session(session)
    store.start_run("r-1", session.session_id, "x", prompt_version="p0", tool_schema_version="ts-1")

    other = Store(db, owner="process-b")
    runtime = AgentRuntime(
        llm=ScriptedLLM([ModelResponse(text="hi")]),
        tools=build_registry(),
        gateway=MockGateway(),
        store=other,
    )
    import asyncio

    with pytest.raises(RuntimeError, match="租约仍有效"):
        asyncio.run(runtime.resume("r-1"))
    other.close()
    store.close()


async def test_resume_refuses_completed_run(tmp_path: Path):
    """已结束的 Run 再次恢复 = 重复副作用，必须拒绝。"""
    from cabinpilot.runtime.session import Session

    db = tmp_path / "done.db"
    store = Store(db)
    runtime = AgentRuntime(
        llm=ScriptedLLM([ModelResponse(text="好了。")]),
        tools=build_registry(),
        gateway=MockGateway(),
        store=store,
    )
    session = Session.new()
    store.save_session(session)

    result = await runtime.run(
        "你好", session=session, stream=EventStream("r-1", [MemorySink()]), run_id="r-1"
    )
    assert result.state is RunState.COMPLETED

    with pytest.raises(RuntimeError, match="已结束"):
        await runtime.resume("r-1", force=True)
    store.close()
