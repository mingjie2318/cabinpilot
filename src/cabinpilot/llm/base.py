"""模型抽象。

所有实现（云端 OpenAI-compatible / 本地 llama.cpp / 脚本化 mock）都只需实现
`LLMClient.chat`。Runtime 因此可以在无网、无 key 的情况下被确定性测试。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class ToolCall(BaseModel):
    """模型提出的工具调用意图。注意：只是「意图」，不是执行。"""

    id: str
    name: str
    args: dict[str, Any] = Field(default_factory=dict)


class Message(BaseModel):
    role: Role
    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0


class ModelResponse(BaseModel):
    text: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    model: str = "unknown"
    finish_reason: str = "stop"


class LLMError(RuntimeError):
    pass


@runtime_checkable
class LLMClient(Protocol):
    async def chat(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelResponse:
        """messages 是完整上下文；tools 是 OpenAI function-calling 风格 schema。"""
        ...
