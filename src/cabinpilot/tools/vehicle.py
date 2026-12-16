"""车控工具实现：参数校验后的「翻译层」，只做 args -> gateway command 的映射。

业务语义（能不能执行、要不要确认）不在这里，在 policy.py。
这里保持薄，是为了让「安全判定」永远只有一个地方可改。
"""

from __future__ import annotations

from typing import Any

from cabinpilot.gateway.base import Gateway
from cabinpilot.tools.registry import ToolRegistry, ToolSpec
from cabinpilot.tools.schemas import (
    AnswerFromManualArgs,
    GetVehicleStateArgs,
    LockUnlockDoorArgs,
    NavigateToArgs,
    OpenCloseWindowArgs,
    PlayMediaArgs,
    RiskLevel,
    SearchChargingStationArgs,
    SetAcTemperatureArgs,
    SetFanSpeedArgs,
    SetSeatHeatingArgs,
)


# ---- handlers ------------------------------------------------------
async def _get_vehicle_state(args: GetVehicleStateArgs, gateway: Gateway) -> dict[str, Any]:
    state = await gateway.snapshot(purpose="tool_get_vehicle_state")
    if args.fields:
        payload = state.to_dict()
        return {f: payload[f] for f in args.fields if f in payload}
    return state.to_dict()


async def _set_ac_temperature(args: SetAcTemperatureArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute("set_ac", {"zone": args.zone.value, "celsius": args.celsius})


async def _set_fan_speed(args: SetFanSpeedArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute("set_fan", {"zone": args.zone.value, "level": args.level})


async def _set_seat_heating(args: SetSeatHeatingArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute(
        "set_seat_heating", {"seat": args.seat.value, "level": args.level}
    )


async def _open_close_window(args: OpenCloseWindowArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute(
        "set_window",
        {"window": args.window.value, "action": args.action.value, "percent": args.percent},
    )


async def _lock_unlock_door(args: LockUnlockDoorArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute("set_door_lock", {"action": args.action.value})


async def _navigate_to(args: NavigateToArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute("navigate", {"destination": args.destination})


async def _search_charging_station(
    args: SearchChargingStationArgs, gateway: Gateway
) -> dict[str, Any]:
    return await gateway.execute(
        "search_charging",
        {
            "along_route": args.along_route,
            "min_power_kw": args.min_power_kw,
            "limit": args.limit,
        },
    )


async def _play_media(args: PlayMediaArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute("play_media", {"query": args.query})


async def _answer_from_manual(args: AnswerFromManualArgs, gateway: Gateway) -> dict[str, Any]:
    return await gateway.execute("manual_search", {"question": args.question})


# ---- 工具清单（10 个，与 ARCHITECTURE.md 的风险表一致） --------------
def vehicle_tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="get_vehicle_state",
            description="读取当前车况（车速/挡位/电量/空调/车窗/座椅等）。只读，不改变任何状态。",
            args_model=GetVehicleStateArgs,
            handler=_get_vehicle_state,  # type: ignore[arg-type]
            risk=RiskLevel.L0,
            side_effect=False,
        ),
        ToolSpec(
            name="set_ac_temperature",
            description="设置某个分区的空调温度。仅在用户明确温度或确认建议后调用；范围 16–30°C。",
            args_model=SetAcTemperatureArgs,
            handler=_set_ac_temperature,  # type: ignore[arg-type]
            risk=RiskLevel.L1,
            side_effect=True,
            scopes=("climate.write",),
        ),
        ToolSpec(
            name="set_fan_speed",
            description="设置某个分区的风量（0=关，5=最大）。用户说「风大点/小点」时按当前档位加减。",
            args_model=SetFanSpeedArgs,
            handler=_set_fan_speed,  # type: ignore[arg-type]
            risk=RiskLevel.L1,
            side_effect=True,
            scopes=("climate.write",),
        ),
        ToolSpec(
            name="set_seat_heating",
            description="设置座椅加热档位（0=关，3=最热）。座椅无人乘坐时不能开。",
            args_model=SetSeatHeatingArgs,
            handler=_set_seat_heating,  # type: ignore[arg-type]
            risk=RiskLevel.L1,
            side_effect=True,
            scopes=("comfort.write",),
        ),
        ToolSpec(
            name="open_close_window",
            description="开/关车窗。行驶中开窗有风噪与安全风险，系统会要求二次确认。",
            args_model=OpenCloseWindowArgs,
            handler=_open_close_window,  # type: ignore[arg-type]
            risk=RiskLevel.L2,
            side_effect=True,
            scopes=("body.write",),
        ),
        ToolSpec(
            name="lock_unlock_door",
            description="上锁/解锁车门。仅在车辆停稳（P 挡、车速 0）时可用，必须二次确认。",
            args_model=LockUnlockDoorArgs,
            handler=_lock_unlock_door,  # type: ignore[arg-type]
            risk=RiskLevel.L2,
            side_effect=True,
            scopes=("body.write",),
        ),
        ToolSpec(
            name="navigate_to",
            description="设置导航目的地。目的地不明确时先问用户，不要猜。",
            args_model=NavigateToArgs,
            handler=_navigate_to,  # type: ignore[arg-type]
            risk=RiskLevel.L1,
            side_effect=True,
            scopes=("nav.write",),
        ),
        ToolSpec(
            name="search_charging_station",
            description="搜索充电站，可按最低功率筛选（用户说「快充」默认 120kW 以上）。只读。",
            args_model=SearchChargingStationArgs,
            handler=_search_charging_station,  # type: ignore[arg-type]
            risk=RiskLevel.L0,
            side_effect=False,
            timeout_s=8.0,
            scopes=("poi.read",),
        ),
        ToolSpec(
            name="play_media",
            description="播放音乐/播客/电台。用户没说要播什么时先问，不要随机播放。",
            args_model=PlayMediaArgs,
            handler=_play_media,  # type: ignore[arg-type]
            risk=RiskLevel.L0,
            side_effect=True,
            scopes=("media.write",),
        ),
        ToolSpec(
            name="answer_from_manual",
            description="回答车主手册问题（故障灯、充电、保养等）。必须带引用；检索不到就说没有。",
            args_model=AnswerFromManualArgs,
            handler=_answer_from_manual,  # type: ignore[arg-type]
            risk=RiskLevel.L0,
            side_effect=False,
            scopes=("manual.read",),
        ),
    ]


def build_registry(gateway: Gateway | None = None) -> ToolRegistry:
    return ToolRegistry(vehicle_tools())
