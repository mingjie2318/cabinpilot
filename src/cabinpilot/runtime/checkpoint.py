"""断点快照：明确「被杀之后哪些东西能恢复、哪些必须重新做」。

一个 checkpoint 只存**恢复所必需的逻辑状态**，不存消息全文（消息在 session 里）：

    state        状态机停在哪
    steps/tokens 预算已用量（恢复后不能把预算重置成满血）
    seen         本次 Run 已执行过的调用签名（振荡守卫）
    tool_results 已产生的结果摘要（给 CLI/评测用）
    in_flight    由 tool_calls 表推导（intent 有、result 无）

刻意不存：LLM 的中间 token、模型内部状态、网关连接。这些都是可重建或不该持久化的。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cabinpilot.runtime.budget import BudgetTracker
from cabinpilot.runtime.state import RunState


@dataclass
class RunCheckpoint:
    state: str = RunState.THINKING.value
    steps: int = 0
    tokens: int = 0
    elapsed_s: float = 0.0
    seen: list[str] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def capture(
        cls,
        *,
        state: RunState,
        tracker: BudgetTracker,
        seen: set[str],
        tool_results: list[dict[str, Any]],
    ) -> RunCheckpoint:
        return cls(
            state=state.value,
            steps=tracker.steps,
            tokens=tracker.tokens,
            elapsed_s=round(tracker.elapsed_s, 3),
            seen=sorted(seen),
            tool_results=list(tool_results),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "steps": self.steps,
            "tokens": self.tokens,
            "elapsed_s": self.elapsed_s,
            "seen": self.seen,
            "tool_results": self.tool_results,
        }

    @classmethod
    def restore(cls, raw: dict[str, Any] | None) -> RunCheckpoint:
        raw = raw or {}
        return cls(
            state=str(raw.get("state") or RunState.THINKING.value),
            steps=int(raw.get("steps") or 0),
            tokens=int(raw.get("tokens") or 0),
            elapsed_s=float(raw.get("elapsed_s") or 0.0),
            seen=list(raw.get("seen") or []),
            tool_results=list(raw.get("tool_results") or []),
        )

    def apply_to(self, tracker: BudgetTracker) -> None:
        """把预算用量恢复到快照时刻，并把「已经开始的时间」往回拨。"""
        tracker.steps = self.steps
        tracker.tokens = self.tokens
        tracker._started_at = tracker.clock() - self.elapsed_s  # noqa: SLF001


def idem_key(run_id: str, tool: str, args: dict[str, Any], *, occurrence: int = 0) -> str:
    """幂等键：同一 Run 内同一工具同一参数只执行一次。

    occurrence 预留给「故意要调两次」的场景（比如两次不同的音量加减由模型生成不同 args）。
    """
    import hashlib
    import json

    payload = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(f"{run_id}|{tool}|{payload}|{occurrence}".encode("utf-8")).hexdigest()
