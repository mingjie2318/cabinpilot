"""进程内车控模拟器（Gateway 的 mock 实现）。

它不是「假数据」：它同样维护状态、做范围校验、拒绝非法命令、记录审计。
M3 的 C++ 网关会实现同一套语义，Python 侧只换 transport。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from cabinpilot.gateway.base import (
    GatewayError,
    GatewayErrorCode,
    Gear,
    VehicleState,
)

Handler = Callable[[dict[str, Any], VehicleState], dict[str, Any]]


class MockGateway:
    def __init__(self, state: VehicleState | None = None) -> None:
        self._state = state or VehicleState()
        self.audit: list[dict[str, Any]] = []
        self._handlers: dict[str, Handler] = {
            "get_state": self._get_state,
            "set_ac": self._set_ac,
            "set_fan": self._set_fan,
        }

    async def snapshot(self) -> VehicleState:
        return self._state

    async def execute(self, command: str, args: dict[str, Any]) -> dict[str, Any]:
        handler = self._handlers.get(command)
        if handler is None:
            raise GatewayError(GatewayErrorCode.UNSUPPORTED, f"网关不支持命令: {command}")
        try:
            data = handler(args, self._state)
        except GatewayError as exc:
            self._audit(command, args, ok=False, error=str(exc.code))
            raise
        self._audit(command, args, ok=True, data=data)
        return data

    # ---- 命令实现 -------------------------------------------------
    def _get_state(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        fields = args.get("fields")
        full = state.to_dict()
        if fields:
            missing = [f for f in fields if f not in full]
            if missing:
                raise GatewayError(GatewayErrorCode.INVALID_ARGS, f"未知字段: {missing}")
            return {f: full[f] for f in fields}
        return full

    def _set_ac(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        zone = args["zone"]
        celsius = float(args["celsius"])
        if zone not in state.ac:
            raise GatewayError(GatewayErrorCode.INVALID_ARGS, f"未知分区: {zone}")
        # 第二道防线：即使上层校验被绕过，网关也不接受越界值。
        if not 16.0 <= celsius <= 30.0:
            raise GatewayError(
                GatewayErrorCode.SAFETY_VIOLATION, f"空调温度越界: {celsius}（允许 16–30）"
            )
        ac = state.ac[zone]
        ac.celsius = celsius
        ac.fan = ac.fan or 1
        return {"zone": zone, "ac": ac.to_dict()}

    def _set_fan(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        zone = args["zone"]
        level = int(args["level"])
        if zone not in state.ac:
            raise GatewayError(GatewayErrorCode.INVALID_ARGS, f"未知分区: {zone}")
        if not 0 <= level <= 5:
            raise GatewayError(GatewayErrorCode.SAFETY_VIOLATION, f"风量越界: {level}（允许 0–5）")
        state.ac[zone].fan = level
        return {"zone": zone, "ac": state.ac[zone].to_dict()}

    def _audit(
        self, command: str, args: dict[str, Any], *, ok: bool, **extra: Any
    ) -> None:
        self.audit.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "command": command,
                "args": args,
                "ok": ok,
                "gear": str(self._state.gear),
                "speed_kmh": self._state.speed_kmh,
                **extra,
            }
        )


def default_state(**overrides: Any) -> VehicleState:
    """评测/演示用的可复现初始车况。"""
    state = VehicleState()
    for key, value in overrides.items():
        setattr(state, key, value)
    return state
