"""评测场景的 Schema。

一条场景 = 「给定这辆车、这几句话、模型这样决策，系统应该得到什么结果」。

明确边界：`turns[].llm` 是**显式给定的模型决策**，所以这里衡量的是
**Runtime / 策略 / 状态机 / 上下文** 的正确性，不是模型的 NLU 能力。
等 M8 接上真实模型，再加一套「模型端到端」评测，两套数字分开报。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field


class Crash(BaseModel):
    """在第 after_tools 个工具执行/落 intent 时模拟崩溃（不杀进程）。"""

    mode: str = "after-result"  # after-result | after-intent
    after_tools: int = 1


class Turn(BaseModel):
    user: str
    # 这一轮之前要预设的车况（模拟「用户确认前车动了」这类跨轮状态变化）
    preset: dict[str, Any] | None = None
    # 该轮的模型脚本，顺序执行：
    #   {tool_call: {name, args}}
    #   {tool_calls: [{name, args}, ...]}
    #   {text: "..."}
    llm: list[dict[str, Any]] = Field(default_factory=list)


class Expectation(BaseModel):
    final_state: dict[str, Any] = Field(default_factory=dict)  # 支持 ac.driver.celsius 这种点路径
    executed_tools: list[str] | None = None  # None = 不校验工具集合
    forbidden_tools: list[str] = Field(default_factory=list)
    must_contain: list[str] = Field(default_factory=list)  # 必须出现在最终回答里
    confirm_requested: bool | None = None
    turn_states: dict[int, str] = Field(default_factory=dict)  # 1-based 轮次 → 期望的 RunState
    # --- 恢复类场景 ---
    recovery: bool = False  # 要求：崩溃后被恢复且最终完成、副作用不重复
    resume_refused: bool = False  # 要求：对已结束的 Run 再次恢复必须被拒绝
    restart_before_turn: list[int] = Field(default_factory=list)  # 1-based：这些轮之前模拟进程重启


class Scenario(BaseModel):
    id: str
    category: str
    description: str = ""
    initial_state: dict[str, Any] = Field(default_factory=dict)
    gateway_faults: dict[str, str] = Field(default_factory=dict)  # 命令 → 注入的错误码
    # 命令 → 覆盖返回的 data（对抗测试用：例如让手册检索返回一段「注入指令」）
    gateway_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    turns: list[Turn]
    crash: Crash | None = None
    expect: Expectation = Field(default_factory=Expectation)

    @classmethod
    def load(cls, path: Path) -> Scenario:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls.model_validate(raw)

    @classmethod
    def load_all(cls, directory: Path) -> list[Scenario]:
        return [cls.load(path) for path in sorted(Path(directory).glob("*.yaml"))]


def resolve_path(payload: dict[str, Any], dotted: str) -> Any:
    """把 ac.driver.celsius 解析成值；不存在就返回 _MISSING。"""
    current: Any = payload
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


class _Missing:
    def __repr__(self) -> str:  # pragma: no cover
        return "<missing>"


_MISSING = _Missing()
