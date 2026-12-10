"""车控工具实现：参数校验后的「翻译层」，只做 args -> gateway command 的映射。

业务语义（能不能执行、要不要确认）不在这里，在 policy.py（M2）。
这里保持薄，是为了让「安全判定」永远只有一个地方可改。
"""

from __future__ import annotations

from typing import Any

from cabinpilot.gateway.base import Gateway
from cabinpilot.tools.registry import ToolRegistry, ToolSpec
from cabinpilot.tools.schemas import (
    GetVehicleStateArgs,
    RiskLevel,
    SetAcTemperatureArgs,
    SetFanSpeedArgs,
)


async def _get_vehicle_state(args: GetVehicleStateArgs, gateway: Gateway) -> dict[str, Any]:
    state = await gateway.snapshot()
    if args.fields:
        payload = state.to_dict()
        return {f: payload[f] for f in args.fields if f in payload}
    return state.to_dict()


async def _set_ac_temperature(args: SetAcTemperatureArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute("set_ac", {"zone": args.zone.value, "celsius": args.celsius})


async def _set_fan_speed(args: SetFanSpeedArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute("set_fan", {"zone": args.zone.value, "level": args.level})


def vehicle_tools() -> list[ToolSpec]:
    """M0 先有 3 个；M2 补到 10 个（车窗/门锁/座椅/导航/充电/媒体/手册）。"""
    return [
        ToolSpec(
            name="get_vehicle_state",
            description="读取当前车况（车速/挡位/电量/空调/车窗等）。只读，不改变任何状态。",
            args_model=GetVehicleStateArgs,
            handler=_get_vehicle_state,  # type: ignore[arg-type]
            risk=RiskLevel.L0,
            side_effect=False,
            idempotent=True,
        ),
        ToolSpec(
            name="set_ac_temperature",
            description="设置某个分区的空调温度。仅在用户明确温度或确认建议后调用。",
            args_model=SetAcTemperatureArgs,
            handler=_set_ac_temperature,  # type: ignore[arg-type]
            risk=RiskLevel.L1,
            side_effect=True,
            idempotent=True,
            scopes=("climate.write",),
        ),
        ToolSpec(
            name="set_fan_speed",
            description="设置某个分区的风量（0=关，5=最大）。空调开启后才有意义。",
            args_model=SetFanSpeedArgs,
            handler=_set_fan_speed,  # type: ignore[arg-type]
            risk=RiskLevel.L1,
            side_effect=True,
            idempotent=True,
            scopes=("climate.write",),
        ),
    ]


def build_registry(gateway: Gateway | None = None) -> ToolRegistry:
    return ToolRegistry(vehicle_tools())
