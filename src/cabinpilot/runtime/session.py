"""会话：跨轮的任务状态、历史、待确认项。

为什么单独抽 Session：
- 上下文压缩需要「跨轮事实」（TaskState），它不属于某一次模型调用；
- 待确认项要能在「这一轮挂起、下一轮继续」之间存活（M4 换成 checkpoint）；
- 演示场景 1（"我有点冷" → "24 度" → "副驾也一样"）本质就是同一个 Session 里的三轮。

M2 的 Session 只在内存里；M4 落 SQLite 后接口不变。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from cabinpilot.llm.base import Message, Role
from cabinpilot.runtime.context import TaskState

# 确认/取消的词表。保守原则：**拿不准就当没确认**（宁可多问一次）。
# cancel 用子串匹配（误取消比误执行安全）；
# confirm 只有强动词允许子串，弱肯定词（行/好/嗯/对）必须整句匹配，
# 否则「这个功能挺行的」会被当成授权。
_CANCEL_WORDS = ("取消", "算了", "不用", "不要", "不行", "不可以", "别", "停止", "退出")
_STRONG_CONFIRM = ("确认", "确定", "执行", "继续", "没问题", "可以", "是的")
_WEAK_CONFIRM = frozenset(
    {"行", "好", "嗯", "恩", "对", "是", "好的", "行吧", "好吧", "嗯嗯", "对的对的"}
)
_TRAILING_PARTICLES = "吧了的呀啊呢哦哈"


@dataclass
class PendingConfirmation:
    """在 WAITING_CONFIRMATION 挂起的调用 + 后续未处理的调用。"""

    call_id: str
    tool: str
    args: dict[str, Any]
    reason: str
    risk: str
    rule: str = ""
    remaining: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = field(default_factory=time.monotonic)

    def to_payload(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool": self.tool,
            "args": self.args,
            "reason": self.reason,
            "risk": self.risk,
            "rule": self.rule,
            "remaining": len(self.remaining),
        }

    def waited_s(self) -> float:
        return round(time.monotonic() - self.created_at, 3)


@dataclass
class Session:
    session_id: str = field(default_factory=lambda: f"s-{uuid.uuid4().hex[:8]}")
    task_state: TaskState = field(default_factory=TaskState)
    history: list[Message] = field(default_factory=list)
    pending: PendingConfirmation | None = None
    # 每个工具最近一次成功参数，供「也一样」类继承与 UI 展示
    slots: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def new(cls, session_id: str | None = None) -> Session:
        return cls(session_id=session_id or f"s-{uuid.uuid4().hex[:8]}")

    def record_utterance(self, text: str) -> None:
        self.history.append(Message(role=Role.USER, content=text))

    def record_assistant(self, text: str | None) -> None:
        self.history.append(Message(role=Role.ASSISTANT, content=text))

    def record_slot(self, tool: str, args: dict[str, Any]) -> None:
        self.slots[tool] = args

    def begin_pending(self, pending: PendingConfirmation) -> None:
        self.pending = pending
        self.task_state.pending_confirmation = f"{pending.tool} {pending.args}：{pending.reason}"

    def clear_pending(self) -> None:
        self.pending = None
        self.task_state.pending_confirmation = None

    @property
    def has_pending(self) -> bool:
        return self.pending is not None


def classify_confirmation(text: str) -> str | None:
    """把一句话分成 confirm / cancel / None。

    只在「有挂起调用」时才调用；不确定就返回 None，让 Runtime 按普通输入处理
    （不能把随口的「行吧」当成对危险操作的授权）。
    """
    normalized = text.strip().replace("。", "").replace("！", "").replace("!", "")
    if not normalized:
        return None
    if any(word in normalized for word in _CANCEL_WORDS):
        return "cancel"
    if normalized in _WEAK_CONFIRM:
        return "confirm"
    core = normalized.rstrip(_TRAILING_PARTICLES)
    if core in _WEAK_CONFIRM:
        return "confirm"
    if any(word in normalized for word in _STRONG_CONFIRM):
        return "confirm"
    return None
