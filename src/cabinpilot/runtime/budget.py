"""预算：max_steps / max_tokens / wall_clock 三重熔断。

Agent 跑飞的两个常见原因：模型反复调工具（没有步数上限）、上下文越滚越大
（没有 token 上限）。所以预算由 Runtime 强制，不靠 prompt 请求模型「别循环」。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Callable


class BudgetKind(StrEnum):
    STEPS = "steps"
    TOKENS = "tokens"
    WALL_CLOCK = "wall_clock"


@dataclass(frozen=True)
class Budget:
    max_steps: int = 12
    max_tokens: int = 32000
    wall_clock_s: float = 60.0
    tool_timeout_s: float = 5.0


@dataclass(frozen=True)
class BudgetExceeded(RuntimeError):
    kind: BudgetKind
    limit: float
    used: float

    def __str__(self) -> str:
        return f"预算超限: {self.kind} used={self.used} limit={self.limit}"


@dataclass
class BudgetTracker:
    budget: Budget
    clock: Callable[[], float] = time.monotonic
    steps: int = 0
    tokens: int = 0
    _started_at: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self._started_at = self.clock()

    @property
    def elapsed_s(self) -> float:
        return self.clock() - self._started_at

    def remaining_s(self) -> float:
        return max(0.0, self.budget.wall_clock_s - self.elapsed_s)

    def check(self) -> None:
        """检查 token / 墙钟预算。步数由 start_step 单独管。"""
        if self.tokens > self.budget.max_tokens:
            raise BudgetExceeded(BudgetKind.TOKENS, self.budget.max_tokens, self.tokens)
        if self.elapsed_s > self.budget.wall_clock_s:
            raise BudgetExceeded(BudgetKind.WALL_CLOCK, self.budget.wall_clock_s, round(self.elapsed_s, 3))

    def start_step(self) -> int:
        """开始一次模型调用前计数；超限直接拒绝，不增加计数。"""
        if self.steps >= self.budget.max_steps:
            raise BudgetExceeded(BudgetKind.STEPS, self.budget.max_steps, self.steps)
        self.steps += 1
        self.check()
        return self.steps

    def record_usage(self, prompt_tokens: int = 0, completion_tokens: int = 0) -> None:
        self.tokens += max(0, prompt_tokens) + max(0, completion_tokens)

    def snapshot(self) -> dict[str, float]:
        return {
            "steps": self.steps,
            "tokens": self.tokens,
            "elapsed_s": round(self.elapsed_s, 3),
        }
