"""脚本化 mock 模型。

存在的理由不是「省 API 钱」，而是三件事：
1. 单测/评测必须是确定性的（真模型每次输出都可能变）；
2. 现场演示翻车时能一键切到 mock（架构一样，只换模型）；
3. 开发 Runtime 时不被模型的不稳定输出阻塞。

它模拟了两件真实模型的能力：**看到工具结果后给最终答复**、**槽位继承**
（`inherit_tool`，"副驾也一样"）。真实模型是靠理解上下文，这里靠规则，
所以能力边界写清楚，不拿 mock 的成绩当模型成绩。
"""

from __future__ import annotations

import json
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


class PipelineLLM:
    """无状态的多步演示模型：按「历史里已有几条工具结果」决定下一步。

    关键性质：不依赖内存里的脚本游标。进程被 kill -9 后重启、history 从 SQLite
    读回来，它仍然会给出同一条下一步 —— 这是做恢复测试的前提。
    """

    def __init__(self, steps: list[ToolCall | str], *, model: str = "mock-pipeline") -> None:
        if not steps:
            raise ValueError("PipelineLLM 至少需要一步")
        self.steps = steps
        self.model = model
        self.calls: list[list[Message]] = []

    async def chat(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelResponse:
        self.calls.append(messages)
        done = sum(1 for m in messages if m.role == Role.TOOL)
        step = self.steps[min(done, len(self.steps) - 1)]
        usage = Usage(prompt_tokens=_approx_tokens(messages), latency_ms=0.0)
        if isinstance(step, ToolCall):
            return ModelResponse(
                tool_calls=[
                    ToolCall(
                        id=f"call_pipe_{done + 1}",
                        name=step.name,
                        args=dict(step.args),
                    )
                ],
                usage=usage,
                model=self.model,
            )
        return ModelResponse(text=str(step), usage=usage, model=self.model)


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
        usage = Usage(
            prompt_tokens=_approx_tokens(messages),
            latency_ms=(time.perf_counter() - started) * 1000,
        )

        # 已经有工具结果 → 像真模型一样基于结果给最终答复（而不是再提一次同样的调用）。
        last_user = max((i for i, m in enumerate(messages) if m.role == Role.USER), default=-1)
        tool_msgs = [m for m in messages[last_user + 1 :] if m.role == Role.TOOL]
        if tool_msgs:
            return ModelResponse(
                text=_render(tool_msgs[-1].content or ""), usage=usage, model=self.model
            )

        utterance = next((m.content or "" for m in reversed(messages) if m.role == Role.USER), "")
        rule = self._match(utterance)

        if tool_name := rule.get("inherit_tool"):
            inherited = _last_tool_args(messages, tool_name)
            if inherited is not None:
                args = {**inherited, **(rule.get("args_override") or {})}
                return ModelResponse(
                    tool_calls=[ToolCall(id="call_mock_1", name=tool_name, args=args)],
                    usage=usage,
                    model=self.model,
                )

        if call := rule.get("tool_call"):
            return ModelResponse(
                tool_calls=[
                    ToolCall(id="call_mock_1", name=call["name"], args=call.get("args") or {})
                ],
                usage=usage,
                model=self.model,
            )
        return ModelResponse(
            text=rule.get("text") or "（mock）我听懂了，但这个演示脚本里没有对应动作。",
            usage=usage,
            model=self.model,
        )


def _last_tool_args(messages: list[Message], tool_name: str) -> dict[str, Any] | None:
    """从历史里的 assistant tool_calls 找该工具最近一次参数（槽位继承用）。"""
    for message in reversed(messages):
        for call in message.tool_calls:
            if call.name == tool_name:
                return dict(call.args)
    return None


def _approx_tokens(messages: list[Message]) -> int:
    """粗估：中文约 1 字 1 token。M8 会用真 tokenizer 替换。"""
    return sum(len(m.content or "") for m in messages)


_ZONE = {"driver": "主驾", "passenger": "副驾", "rear": "后排"}
_WINDOW = {"driver": "主驾", "passenger": "副驾", "rear_left": "左后", "rear_right": "右后"}


def _render(raw: str) -> str:
    """把工具结果渲染成一句人话，纯粹为了让 mock 演示像真的。"""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return "（mock）操作已完成。"
    if not isinstance(payload, dict):
        return "（mock）操作已完成。"
    if not payload.get("ok", True):
        return f"（mock）没能执行：{payload.get('reason', payload.get('code', '未知原因'))}"

    tool, data = payload.get("tool"), payload.get("data") or {}
    if tool == "set_ac_temperature":
        return f"{_ZONE.get(data.get('zone'), '主驾')}已调到 {data['ac']['celsius']:.0f}°C。"
    if tool == "set_fan_speed":
        return f"{_ZONE.get(data.get('zone'), '主驾')}风量已设为 {data['ac']['fan']} 档。"
    if tool == "open_close_window":
        state = "关闭" if not data.get("open_pct") else f"打开 {data['open_pct']}%"
        return f"{_WINDOW.get(data.get('window'), '车窗')}车窗已{state}。"
    if tool == "lock_unlock_door":
        return "车门已上锁。" if data.get("doors_locked") else "车门已解锁。"
    if tool == "set_seat_heating":
        level = data.get("level", 0)
        state = "关闭" if not level else f"设为 {level} 档"
        return f"{_ZONE.get(data.get('seat'), '')}座椅加热已{state}。"
    if tool == "navigate_to":
        return f"已导航到{data.get('destination')}，预计 {data.get('eta_min', '-')} 分钟。"
    if tool == "search_charging_station":
        stations = data.get("stations") or []
        if not stations:
            return f"没找到 {data.get('min_power_kw', '')}kW 以上的充电站。"
        top = stations[0]
        return (
            f"找到 {len(stations)} 个充电站，最近的是{top['name']}"
            f"（{top['power_kw']}kW，排队 {top['queue']} 人）。"
        )
    if tool == "play_media":
        return f"正在播放{data.get('now_playing')}。"
    if tool == "answer_from_manual":
        citation = (data.get("citations") or [{}])[0]
        return f"{data.get('answer')}（引用：{citation.get('doc')} {citation.get('section')}）"
    if tool == "get_vehicle_state":
        if "speed_kmh" in data:
            ac = data.get("ac", {}).get("driver", {})
            return (
                f"车速 {data['speed_kmh']:.0f} km/h，{data.get('gear')} 挡，"
                f"电量 {data.get('battery_pct', 0):.0f}%，主驾 {ac.get('celsius', 0):.0f}°C。"
            )
        if "ac" in data:
            ac = data["ac"]["driver"]
            return f"主驾空调 {ac['celsius']:.0f}°C、风量 {ac['fan']} 档。"
    return "（mock）操作已完成。"
