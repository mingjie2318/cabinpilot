from __future__ import annotations

import pytest

from cabinpilot.runtime.state import (
    InvalidTransition,
    RunState,
    StateMachine,
    allowed_next,
)


def test_happy_path_transitions():
    sm = StateMachine()
    for state in (
        RunState.LISTENING,
        RunState.THINKING,
        RunState.WAITING_TOOL,
        RunState.EXECUTING,
        RunState.THINKING,
        RunState.RESPONDING,
        RunState.COMPLETED,
    ):
        sm.apply(state)
    assert sm.state is RunState.COMPLETED
    assert sm.is_terminal
    assert len(sm.history) == 7


def test_terminal_states_have_no_exit():
    for state in (
        RunState.COMPLETED,
        RunState.CANCELLED,
        RunState.FAILED,
        RunState.BLOCKED,
    ):
        assert allowed_next(state) == frozenset()


def test_illegal_transition_rejected():
    sm = StateMachine()
    with pytest.raises(InvalidTransition):
        sm.apply(RunState.EXECUTING)  # IDLE 不能直接执行


def test_waiting_confirmation_is_resumable_not_failed():
    """确认态是等待态：既能继续执行，也能被取消，但不会被当成失败。"""
    sm = StateMachine()
    sm.apply(RunState.LISTENING)
    sm.apply(RunState.THINKING)
    sm.apply(RunState.WAITING_CONFIRMATION)
    assert not sm.is_terminal
    assert sm.can(RunState.EXECUTING)
    assert sm.can(RunState.CANCELLED)
    sm.apply(RunState.EXECUTING)
    sm.apply(RunState.THINKING)
    assert sm.state is RunState.THINKING


def test_cancel_from_any_running_state():
    sm = StateMachine()
    sm.apply(RunState.LISTENING)
    sm.apply(RunState.THINKING)
    sm.apply(RunState.CANCELLED)
    assert sm.is_terminal


def test_waiting_tool_can_suspend_for_confirmation():
    """策略要求确认时：WAITING_TOOL 直接进 WAITING_CONFIRMATION，不能先执行。"""
    sm = StateMachine()
    sm.apply(RunState.LISTENING)
    sm.apply(RunState.THINKING)
    sm.apply(RunState.WAITING_TOOL)
    sm.apply(RunState.WAITING_CONFIRMATION)
    assert not sm.is_terminal
    assert sm.can(RunState.EXECUTING)


def test_executing_self_loop_for_batch():
    """一次模型回复里多个 tool call：同一批执行中不反复穿越状态机。"""
    sm = StateMachine()
    sm.apply(RunState.LISTENING)
    sm.apply(RunState.THINKING)
    sm.apply(RunState.WAITING_TOOL)
    sm.apply(RunState.EXECUTING)
    sm.apply(RunState.EXECUTING)
    sm.apply(RunState.THINKING)
    assert sm.state is RunState.THINKING


def test_rejected_tools_can_go_back_to_thinking():
    """模型提了 tool call 但全被参数校验拒绝时，不应进入 EXECUTING。"""
    sm = StateMachine()
    sm.apply(RunState.LISTENING)
    sm.apply(RunState.THINKING)
    sm.apply(RunState.WAITING_TOOL)
    sm.apply(RunState.THINKING)
    assert sm.state is RunState.THINKING
