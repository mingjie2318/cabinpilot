from __future__ import annotations

import time
from pathlib import Path

import pytest

from cabinpilot.llm.base import Message, Role, ToolCall
from cabinpilot.runtime.checkpoint import RunCheckpoint, idem_key
from cabinpilot.runtime.events import Event, EventStream, EventType
from cabinpilot.runtime.session import PendingConfirmation, Session
from cabinpilot.runtime.state import RunState
from cabinpilot.runtime.store import Store


@pytest.fixture
def store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "test.db")
    yield store
    store.close()


def _event(run_id: str = "r-1", seq: int = 1) -> Event:
    return EventStream(run_id).emit(EventType.ANSWER, text="hi")


def test_session_roundtrip(store: Store):
    session = Session.new("s-1")
    session.record_utterance("我有点冷")
    session.history.append(
        Message(
            role=Role.ASSISTANT,
            tool_calls=[ToolCall(id="c1", name="set_ac_temperature", args={"celsius": 24})],
        )
    )
    session.task_state.goal = "调温"
    session.task_state.record_constraint("主驾 24°C")
    session.record_slot("set_ac_temperature", {"zone": "driver", "celsius": 24})
    session.begin_pending(
        PendingConfirmation(
            call_id="c1",
            tool="open_close_window",
            args={"window": "driver", "action": "open"},
            reason="行驶中",
            risk="L2",
            rule="window_while_driving",
            remaining=[{"id": "c2", "name": "set_fan_speed", "args": {"zone": "driver", "level": 2}}],
        )
    )
    store.save_session(session)

    loaded = store.load_session("s-1")
    assert loaded.session_id == "s-1"
    assert loaded.task_state.goal == "调温"
    assert loaded.task_state.constraints == ["主驾 24°C"]
    assert loaded.slots["set_ac_temperature"]["celsius"] == 24
    assert loaded.pending is not None
    assert loaded.pending.tool == "open_close_window"
    assert loaded.pending.remaining[0]["name"] == "set_fan_speed"
    assert loaded.history[1].tool_calls[0].name == "set_ac_temperature"


def test_run_lifecycle(store: Store):
    store.start_run(
        "r-1", "s-1", "把空调调到24度", prompt_version="p0", tool_schema_version="ts-1"
    )
    run = store.get_run("r-1")
    assert run and run["status"] == "RUNNING"
    assert run["lease_expires_at"] > time.time()

    store.finish_run("r-1", "COMPLETED", state="COMPLETED", answer="好了")
    run = store.get_run("r-1")
    assert run["status"] == "COMPLETED"
    assert run["answer"] == "好了"
    assert run["lease_expires_at"] is None


def test_orphan_detection(store: Store):
    """租约过期 = 上次进程很可能已经死了（kill -9 / 断电）。"""
    store.start_run(
        "r-1", "s-1", "x", prompt_version="p0", tool_schema_version="ts-1", lease_ttl_s=-1
    )
    assert [row["run_id"] for row in store.orphan_runs()] == ["r-1"]


def test_lease_prevents_concurrent_takeover(store: Store):
    """两个进程同时恢复同一个 Run 是灾难：默认必须拒绝，force 才接管。"""
    store.start_run("r-1", "s-1", "x", prompt_version="p0", tool_schema_version="ts-1")
    assert store.claim_run("r-1") is False
    assert store.claim_run("r-1", force=True) is True


def test_alive_run_is_not_an_orphan(store: Store):
    store.start_run("r-1", "s-1", "x", prompt_version="p0", tool_schema_version="ts-1")
    assert store.orphan_runs() == []


def test_events_are_persisted_and_unique(store: Store):
    event = _event()
    store.append_event(event)
    store.append_event(event)  # UNIQUE(run_id, seq) → 不重复插
    events = store.events_for("r-1")
    assert len(events) == 1
    assert events[0]["type"] == "answer"
    assert events[0]["payload"]["text"] == "hi"


def test_events_keep_order(store: Store):
    stream = EventStream("r-1")
    for i in range(3):
        store.append_event(stream.emit(EventType.CONTEXT_BUILT, i=i))
    assert [row["seq"] for row in store.events_for("r-1")] == [1, 2, 3]


def test_tool_call_journal_is_the_idempotency_gate(store: Store):
    key = idem_key("r-1", "set_ac_temperature", {"zone": "driver", "celsius": 24})
    assert store.begin_tool_call(
        idem_key=key, run_id="r-1", call_id="c1", tool="set_ac_temperature",
        args={"zone": "driver", "celsius": 24}, risk="L1", idempotent=True,
    ) is True
    # 同一个 key 第二次写不进去 —— 唯一索引就是闸门
    assert store.begin_tool_call(
        idem_key=key, run_id="r-1", call_id="c1", tool="set_ac_temperature",
        args={"zone": "driver", "celsius": 24}, risk="L1", idempotent=True,
    ) is False

    assert len(store.in_flight_calls("r-1")) == 1
    store.finish_tool_call(key, "OK", {"tool": "set_ac_temperature", "ok": True, "data": {}})
    assert store.in_flight_calls("r-1") == []
    stored = store.get_tool_call(key)
    assert stored and stored["status"] == "OK" and stored["result"]["ok"] is True


def test_checkpoints_are_append_only(store: Store):
    store.save_checkpoint("r-1", {"state": "THINKING", "steps": 1})
    store.save_checkpoint("r-1", {"state": "EXECUTING", "steps": 2})

    assert store.latest_checkpoint("r-1") == {"state": "EXECUTING", "steps": 2}
    assert [c["steps"] for c in store.checkpoints_for("r-1")] == [1, 2]


def test_checkpoint_capture_and_restore_keeps_budget():
    from cabinpilot.runtime.budget import Budget, BudgetTracker

    tracker = BudgetTracker(Budget(max_steps=12))
    tracker.start_step()
    tracker.record_usage(100, 20)
    checkpoint = RunCheckpoint.capture(
        state=RunState.EXECUTING, tracker=tracker, seen={"a"}, tool_results=[{"tool": "x"}]
    )
    raw = checkpoint.to_dict()

    fresh = BudgetTracker(Budget(max_steps=12))
    RunCheckpoint.restore(raw).apply_to(fresh)
    assert fresh.steps == 1
    assert fresh.tokens == 120
    assert checkpoint.seen == ["a"]
    assert checkpoint.tool_results == [{"tool": "x"}]


def test_idem_key_is_stable_and_arg_order_insensitive():
    a = idem_key("r-1", "set_ac_temperature", {"zone": "driver", "celsius": 24})
    b = idem_key("r-1", "set_ac_temperature", {"celsius": 24, "zone": "driver"})
    c = idem_key("r-2", "set_ac_temperature", {"zone": "driver", "celsius": 24})
    assert a == b
    assert a != c


def test_counts(store: Store):
    store.save_session(Session.new("s-1"))
    assert store.counts()["sessions"] == 1
