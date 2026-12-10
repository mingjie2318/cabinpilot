"""工具注册表。

每个工具必须声明：参数 Schema、风险等级、是否有副作用、是否幂等、超时。
这些字段不是文档，是 Runtime 用来做校验/门控/重试/审计的运行时输入。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable

from pydantic import BaseModel, ValidationError

from cabinpilot.gateway.base import Gateway
from cabinpilot.tools.schemas import RiskLevel

ToolHandler = Callable[[BaseModel, Gateway], Awaitable[dict[str, Any]]]


class ToolError(RuntimeError):
    pass


class ToolNotFound(ToolError):
    def __init__(self, name: str, available: Iterable[str]) -> None:
        super().__init__(f"未知工具: {name}（可用: {sorted(available)}）")
        self.name = name


class ToolArgError(ToolError):
    """参数非法。注意：这是「拒绝」，不是「重试」——参数错重试没有意义。"""

    def __init__(self, name: str, errors: list[dict[str, Any]]) -> None:
        detail = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}" for err in errors
        )
        super().__init__(f"工具 {name} 参数非法: {detail}")
        self.name = name
        self.errors = errors


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: ToolHandler
    risk: RiskLevel = RiskLevel.L0
    side_effect: bool = False
    idempotent: bool = True
    timeout_s: float = 5.0
    scopes: tuple[str, ...] = ()

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": _strip_titles(self.args_model.model_json_schema()),
            },
        }


def _strip_titles(node: Any) -> Any:
    """pydantic 会塞很多 title，模型看得懂但浪费 token。"""
    if isinstance(node, dict):
        return {k: _strip_titles(v) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_strip_titles(v) for v in node]
    return node


class ToolRegistry:
    def __init__(self, specs: Iterable[ToolSpec] = ()) -> None:
        self._specs: dict[str, ToolSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ToolError(f"工具重复注册: {spec.name}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        try:
            return self._specs[name]
        except KeyError:
            raise ToolNotFound(name, self._specs) from None

    def names(self) -> list[str]:
        return list(self._specs)

    def specs(self) -> list[ToolSpec]:
        return list(self._specs.values())

    def schemas(self) -> list[dict[str, Any]]:
        return [spec.openai_schema() for spec in self._specs.values()]

    def validate(self, name: str, raw_args: dict[str, Any]) -> BaseModel:
        spec = self.get(name)
        try:
            return spec.args_model.model_validate(raw_args)
        except ValidationError as exc:
            raise ToolArgError(name, exc.errors()) from None
