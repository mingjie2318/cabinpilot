"""上下文组装与压缩。

设计要点（也是面试要讲的）：

1. **分层 + 优先级**，不是把所有历史拼起来。
2. **结构化状态兜底**：压缩可以把聊天记录丢掉，但 `TaskState`（目标/约束/已执行/
   待确认/失败原因）永远在。压缩丢的是「过程」，不是「事实」。
3. **工具原始结果外置**（artifact），上下文只留结论，避免大 JSON 稀释注意力。
4. **预算内成包**：`max_tokens * compress_at` 是工作上限，给输出留空间。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable

from cabinpilot.llm.base import Message, Role
from cabinpilot.runtime.tokens import TokenCounter

TASK_STATE_HEADER = "【任务状态】"
SUMMARY_HEADER = "早期对话摘要（原文已省略，完整记录见 trace）"


@dataclass
class TaskState:
    """跨轮事实：压缩时唯一不能丢的东西。"""

    goal: str = ""
    constraints: list[str] = field(default_factory=list)
    executed: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    pending_confirmation: str | None = None

    def record_constraint(self, text: str) -> None:
        self._append(self.constraints, text)

    def record_action(self, text: str) -> None:
        self._append(self.executed, text)

    def record_failure(self, text: str) -> None:
        self._append(self.failures, text)

    @staticmethod
    def _append(bucket: list[str], text: str, keep: int = 8) -> None:
        text = text.strip()
        if not text or text in bucket:
            return
        bucket.append(text)
        del bucket[:-keep]

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "constraints": list(self.constraints),
            "executed": list(self.executed),
            "failures": list(self.failures),
            "pending_confirmation": self.pending_confirmation,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> TaskState:
        if not raw:
            return cls()
        return cls(
            goal=raw.get("goal", ""),
            constraints=list(raw.get("constraints") or []),
            executed=list(raw.get("executed") or []),
            failures=list(raw.get("failures") or []),
            pending_confirmation=raw.get("pending_confirmation"),
        )

    def render(self) -> str:
        lines = [TASK_STATE_HEADER, f"目标：{self.goal or '（未设置）'}"]
        if self.constraints:
            lines.append("用户约束：" + "；".join(self.constraints))
        if self.executed:
            lines.append("已执行：" + "；".join(self.executed))
        if self.pending_confirmation:
            lines.append("待确认：" + self.pending_confirmation)
        if self.failures:
            lines.append("失败/拒绝：" + "；".join(self.failures))
        return "\n".join(lines)


@dataclass
class ContextPack:
    messages: list[Message]
    tokens: int
    budget: int
    layers: dict[str, int] = field(default_factory=dict)
    dropped: list[str] = field(default_factory=list)
    over_budget: bool = False

    def trace_payload(self) -> dict[str, Any]:
        return {
            "context_tokens": self.tokens,
            "context_budget": self.budget,
            "layers": self.layers,
            "dropped": self.dropped,
            "over_budget": self.over_budget,
        }


class ContextBuilder:
    def __init__(
        self,
        max_tokens: int = 8192,
        *,
        recent_messages: int = 8,
        compress_at: float = 0.7,
        counter: TokenCounter | None = None,
    ) -> None:
        self.max_tokens = max_tokens
        self.recent_messages = max(2, recent_messages)
        self.compress_at = min(1.0, max(0.1, compress_at))
        self.counter = counter or TokenCounter()

    @property
    def budget(self) -> int:
        return int(self.max_tokens * self.compress_at)

    def build(
        self,
        *,
        system_prompt: str,
        history: Iterable[Message],
        task_state: TaskState,
        memory: Iterable[Message] = (),
        rag: Iterable[Message] = (),
    ) -> ContextPack:
        recent, older = self._split(list(history))
        summary_box = [summarize_older(older)]
        mem = list(memory)
        docs = list(rag)
        dropped: list[str] = []

        def pack() -> list[Message]:
            messages = [
                Message(role=Role.SYSTEM, content=system_prompt),
                Message(role=Role.SYSTEM, content=task_state.render()),
                *mem,
                *docs,
            ]
            if summary_box[0]:
                messages.append(Message(role=Role.SYSTEM, content=summary_box[0]))
            messages.extend(recent)
            return messages

        # 压缩顺序 = 从「最可牺牲」到「最后才动」。
        steps = [
            ("drop_rag", lambda: docs.clear()),
            ("drop_memory", lambda: mem.clear()),
            ("drop_summary", lambda: summary_box.__setitem__(0, "")),
            ("stub_tool_results", lambda: _stub_tool_results(recent, keep_last=True)),
            ("trim_recent", lambda: _trim_tail(recent, 2)),
            (
                "shrink_tool_results",
                lambda: _stub_tool_results(recent, keep_last=False, limit=120),
            ),
        ]
        for name, step in steps:
            if self.counter.count_messages(pack()) <= self.budget:
                break
            step()
            dropped.append(name)

        messages = pack()
        tokens = self.counter.count_messages(messages)
        layers = {
            "system": self.counter.count_messages(messages[:2]),
            "memory": self.counter.count_messages(mem),
            "rag": self.counter.count_messages(docs),
            "summary": self.counter.count_text(summary_box[0]),
            "recent": self.counter.count_messages(recent),
        }
        return ContextPack(
            messages=messages,
            tokens=tokens,
            budget=self.budget,
            layers=layers,
            dropped=dropped,
            over_budget=tokens > self.budget,
        )

    def _split(self, history: list[Message]) -> tuple[list[Message], list[Message]]:
        history = [m for m in history if m.role is not Role.SYSTEM]
        if len(history) <= self.recent_messages:
            return history, []
        return history[-self.recent_messages :], history[: -self.recent_messages]


def summarize_older(messages: list[Message], max_chars: int = 320) -> str:
    """结构化摘要，不做「让模型总结」（那会引入幻觉和额外延迟）。

    只抽取三类高价值事实：用户说过什么、调过哪些工具、失败过什么。
    其中「已执行 / 失败」同时也在 TaskState 里，这里保留是为了口吻连贯。
    """
    if not messages:
        return ""
    users: list[str] = []
    tools: list[str] = []
    for message in messages:
        if message.role is Role.USER and message.content:
            text = message.content.strip()
            if text and text not in users:
                users.append(text[:40])
        elif message.role is Role.TOOL and message.content:
            name = _tool_name(message.content)
            if name and name not in tools:
                tools.append(name)

    lines = []
    if users:
        lines.append("用户先前说过：" + " / ".join(users))
    if tools:
        lines.append("先前调用过：" + "、".join(tools))
    if not lines:
        return ""
    text = SUMMARY_HEADER + "\n" + "\n".join(f"- {line}" for line in lines)
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def _tool_name(content: str) -> str | None:
    try:
        payload = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return None
    return payload.get("tool") if isinstance(payload, dict) else None


def _stub_tool_results(messages: list[Message], *, keep_last: bool, limit: int | None = None) -> None:
    """把工具原始结果替换成占位符：保留 tool_call_id 与 artifact 引用，信息可追回。"""
    indices = [i for i, m in enumerate(messages) if m.role is Role.TOOL]
    if keep_last and indices:
        indices = indices[:-1]
    for i in indices:
        message = messages[i]
        content = message.content or ""
        if limit is not None and len(content) <= limit:
            continue
        payload: dict[str, Any] = {
            "tool_result": "omitted",
            "note": "原始结果已省略；需要时重新调用工具或读取 trace/artifact。",
        }
        original = _safe_json(content)
        if isinstance(original, dict):
            if original.get("tool"):
                payload["tool"] = original["tool"]
            if original.get("artifact_id"):
                payload["artifact_id"] = original["artifact_id"]
        messages[i] = Message(
            role=Role.TOOL,
            content=json.dumps(payload, ensure_ascii=False),
            tool_call_id=message.tool_call_id,
        )


def _safe_json(content: str) -> Any:
    try:
        return json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return None


def _trim_tail(messages: list[Message], keep: int) -> None:
    if len(messages) > keep:
        del messages[:-keep]
