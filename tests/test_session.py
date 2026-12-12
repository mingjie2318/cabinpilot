from __future__ import annotations

from cabinpilot.llm.base import Message, Role, ToolCall
from cabinpilot.runtime.session import (
    PendingConfirmation,
    Session,
    classify_confirmation,
)


def pending() -> PendingConfirmation:
    return PendingConfirmation(
        call_id="c1",
        tool="open_close_window",
        args={"window": "driver", "action": "open", "percent": 30},
        reason="行驶中开窗风噪较大",
        risk="L2",
    )


def test_confirm_words():
    for text in ("确认", "确定", "可以", "好的", "嗯", "执行", "行"):
        assert classify_confirmation(text) == "confirm", text


def test_cancel_words():
    for text in ("取消", "算了", "不用了", "不要", "不行", "停止"):
        assert classify_confirmation(text) == "cancel", text


def test_ambiguous_is_not_confirmation():
    """安全默认：拿不准就不当确认，宁可多问一次。"""
    assert classify_confirmation("把空调调到24度") is None
    assert classify_confirmation("") is None
    assert classify_confirmation("这个功能挺行的") is None


def test_cancel_wins_over_confirm():
    assert classify_confirmation("不用了，取消吧") == "cancel"
    assert classify_confirmation("不行") == "cancel"


def test_pending_lifecycle_updates_task_state():
    session = Session.new()
    session.begin_pending(pending())
    assert session.has_pending
    assert "open_close_window" in (session.task_state.pending_confirmation or "")

    session.clear_pending()
    assert not session.has_pending
    assert session.task_state.pending_confirmation is None


def test_session_records_slots_and_history():
    session = Session.new()
    session.record_utterance("副驾也一样")
    session.record_assistant("副驾已调到 24°C。")
    session.record_slot("set_ac_temperature", {"zone": "driver", "celsius": 24})

    assert [m.role for m in session.history] == [Role.USER, Role.ASSISTANT]
    assert session.slots["set_ac_temperature"]["celsius"] == 24


def test_pending_payload_is_json_friendly():
    payload = pending().to_payload()
    assert payload["tool"] == "open_close_window"
    assert payload["risk"] == "L2"
    assert payload["remaining"] == 0


def test_session_history_keeps_tool_call_args_for_inheritance():
    """槽位继承依赖历史里 assistant 的 tool_calls（真实模型靠上下文理解）。"""
    session = Session.new()
    session.history.append(
        Message(
            role=Role.ASSISTANT,
            tool_calls=[
                ToolCall(
                    id="c1",
                    name="set_ac_temperature",
                    args={"zone": "driver", "celsius": 24},
                )
            ],
        )
    )
    last = [c for m in session.history for c in m.tool_calls][-1]
    assert last.args["celsius"] == 24
