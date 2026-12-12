"""Run 状态机。

约定：LLM 只「提议」动作，能不能进入下一步由状态机决定。每一次迁移都会
写进事件流，HMI 只订阅事件、不猜状态。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class RunState(StrEnum):
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    WAITING_TOOL = "WAITING_TOOL"
    EXECUTING = "EXECUTING"
    WAITING_CONFIRMATION = "WAITING_CONFIRMATION"
    RESPONDING = "RESPONDING"
    # 终态
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_STATES


TERMINAL_STATES = frozenset(
    {RunState.COMPLETED, RunState.CANCELLED, RunState.FAILED, RunState.BLOCKED}
)

# 正常路径。另外：任何非终态都可以直接进入 CANCELLED / FAILED（见 allowed_next）。
_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.IDLE: frozenset({RunState.LISTENING}),
    RunState.LISTENING: frozenset({RunState.THINKING, RunState.IDLE}),
    RunState.THINKING: frozenset(
        {
            RunState.WAITING_TOOL,
            RunState.WAITING_CONFIRMATION,
            RunState.RESPONDING,
            RunState.BLOCKED,
        }
    ),
    # 模型提了 tool call，但全部被参数校验拒绝时，直接回到 THINKING（无需执行）。
    # 策略要求确认时，从 WAITING_TOOL 直接进入 WAITING_CONFIRMATION。
    RunState.WAITING_TOOL: frozenset(
        {RunState.EXECUTING, RunState.THINKING, RunState.WAITING_CONFIRMATION}
    ),
    # 执行完回到 THINKING 再问模型；批量调用中途需要确认则停在等待态。
    # EXECUTING 自环：一次模型回复可能有多个 tool call，仍在同一批执行中。
    RunState.EXECUTING: frozenset(
        {RunState.EXECUTING, RunState.THINKING, RunState.WAITING_CONFIRMATION}
    ),
    RunState.WAITING_CONFIRMATION: frozenset(
        {RunState.EXECUTING, RunState.THINKING, RunState.RESPONDING}
    ),
    RunState.RESPONDING: frozenset({RunState.COMPLETED, RunState.IDLE}),
    # 终态无出边：用户再说一句话 = 新的 Run。
    RunState.COMPLETED: frozenset(),
    RunState.CANCELLED: frozenset(),
    RunState.FAILED: frozenset(),
    RunState.BLOCKED: frozenset(),
}

_ALWAYS_ESCAPABLE = frozenset({RunState.CANCELLED, RunState.FAILED})


def allowed_next(state: RunState) -> frozenset[RunState]:
    if state.is_terminal:
        return frozenset()
    return _TRANSITIONS[state] | _ALWAYS_ESCAPABLE


class InvalidTransition(RuntimeError):
    def __init__(self, from_state: RunState, to_state: RunState) -> None:
        super().__init__(f"非法状态迁移: {from_state} -> {to_state}")
        self.from_state = from_state
        self.to_state = to_state


@dataclass(frozen=True)
class Transition:
    from_state: RunState
    to_state: RunState


@dataclass
class StateMachine:
    """一次 Run 的状态机。迁移历史用于回放和排障。"""

    state: RunState = RunState.IDLE
    history: list[Transition] = field(default_factory=list)

    def can(self, to_state: RunState) -> bool:
        return to_state in allowed_next(self.state)

    def apply(self, to_state: RunState) -> Transition:
        if not self.can(to_state):
            raise InvalidTransition(self.state, to_state)
        t = Transition(self.state, to_state)
        self.history.append(t)
        self.state = to_state
        return t

    @property
    def is_terminal(self) -> bool:
        return self.state.is_terminal
