"""脚本化 mock 模型。

存在的理由不是「省 API 钱」，而是三件事：
1. 单测/评测必须是确定性的（真模型每次输出都可能变）；
2. 现场演示翻车时能一键切到 mock（架构一样，只换模型）；
3. 开发 Runtime 时不被模型的不稳定输出阻塞。
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import yaml

from cabinpilot.llm.base import LLMClient, Message, ModelResponse, Role, ToolCall, Usage


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", text).strip().lower()


class ScriptedLLM:
    """按顺序吐出预置响应，用于确定性单测。响应耗尽后返回 fallback 文本。"""

    def __init__(
        self,
        responses: list[ModelResponse],
        *,
        fallback_text: str = "（mock）没有更多预置响应了。",
    ) -> None:
        self._responses = list(responses)
        self._fallback_text = fallback_text
        self.calls: list[list[Message]] = []

    async def chat(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelResponse:
        self.calls.append(messages)
        if self._responses:
            return self._responses.pop(0)
        return ModelResponse(text=self._fallback_text, usage=Usage(), model="mock-scripted")


class RuleLLM:
    """关键词规则 mock：给 CLI demo 和「无 key 演示」用。"""

    def __init__(self, rules: list[dict[str, Any]], *, model: str = "mock-rule") -> None:
        self.rules = rules
        self.model = model
        self.calls: list[list[Message]] = []

    @classmethod
    def from_yaml(cls, path: Path) -> RuleLLM:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls(raw.get("responses") or [])

    def _match(self, utterance: str) -> dict[str, Any]:
        norm = _normalize(utterance)
        for rule in self.rules:
            keywords = rule.get("when") or []
            if any(k == "*" or _normalize(k) in norm for k in keywords):
                return rule
        return {}

    async def chat(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelResponse:
        self.calls.append(messages)
        started = time.perf_counter()
        latency_ms = (time.perf_counter() - started) * 1000
        usage = Usage(prompt_tokens=_approx_tokens(messages), latency_ms=latency_ms)

        # 已经有工具结果 → 像真模型一样基于结果给最终答复（而不是再提一次同样的调用）。
        last_user = max(
            (i for i, m in enumerate(messages) if m.role == Role.USER), default=-1
        )
        tool_msgs = [m for m in messages[last_user + 1 :] if m.role == Role.TOOL]
        if tool_msgs:
            return ModelResponse(text=_render(tool_msgs[-1].content or ""), usage=usage, model=self.model)

        utterance = next(
            (m.content or "" for m in reversed(messages) if m.role == Role.USER), ""
        )
        rule = self._match(utterance)
        if call := rule.get("tool_call"):
            return ModelResponse(
                tool_calls=[ToolCall(id="call_mock_1", name=call["name"], args=call.get("args") or {})],
                usage=usage,
                model=self.model,
            )
        return ModelResponse(
            text=rule.get("text") or "（mock）我听懂了，但这个演示脚本里没有对应动作。",
            usage=usage,
            model=self.model,
        )


def _approx_tokens(messages: list[Message]) -> int:
    """粗估：中文约 1 字 1 token。M8 会用真 tokenizer 替换。"""
    return sum(len(m.content or "") for m in messages)


_ZONE = {"driver": "主驾", "passenger": "副驾", "rear": "后排"}


def _render(raw: str) -> str:
    """把工具结果渲染成一句人话，纯粹为了让 mock 演示像真的。"""
    import json

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return "（mock）操作已完成。"
    if not payload.get("ok", True):
        return f"（mock）没能执行：{payload.get('reason', payload.get('code', '未知原因'))}"

    tool, data = payload.get("tool"), payload.get("data") or {}
    if tool == "set_ac_temperature":
        zone = _ZONE.get(data.get("zone", "driver"), "主驾")
        return f"{zone}已调到 {data['ac']['celsius']:.0f}°C。"
    if tool == "set_fan_speed":
        zone = _ZONE.get(data.get("zone", "driver"), "主驾")
        return f"{zone}风量已设为 {data['ac']['fan']} 档。"
    if tool == "get_vehicle_state":
        if "ac" in data:
            ac = data["ac"]["driver"]
            return f"主驾空调 {ac['celsius']:.0f}°C、风量 {ac['fan']} 档。"
        return f"车速 {data.get('speed_kmh', 0):.0f} km/h，挡位 {data.get('gear', 'P')}，电量 {data.get('battery_pct', 0):.0f}%。"
    return "（mock）操作已完成。"


def as_llm(provider: str, **kwargs: Any) -> LLMClient:
    """工厂骨架：M8 加 openai-compatible 与 llama.cpp 两个实现。"""
    if provider == "mock":
        return RuleLLM.from_yaml(Path(kwargs["script"]))
    raise ValueError(f"暂不支持的 provider: {provider}（M8 接入真实模型）")
