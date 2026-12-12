"""安全策略：**代码判定，不是 Prompt 请求**。

纯函数（`check`）+ 单一入口，所以可以：
- 单测覆盖每一种车况组合；
- 在评测里按 `rule` 归因「这条为什么被拦」；
- 用户确认后**重跑一遍**（车况可能已经变了：确认前 P 挡，确认时已经 30 km/h）。

策略不做的事：不执行、不改状态、不看聊天记录（只看结构化车况 + 工具元数据）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from cabinpilot.gateway.base import Gear, VehicleState
from cabinpilot.tools.registry import ToolSpec
from cabinpilot.tools.schemas import RiskLevel

# 行驶中开窗需要确认的车速阈值（km/h）
DRIVING_SPEED_KMH = 20.0


class DecisionKind(StrEnum):
    ALLOW = "allow"
    NEED_CONFIRM = "need_confirm"
    REJECT = "reject"


@dataclass(frozen=True)
class Decision:
    kind: DecisionKind
    reason: str = ""
    rule: str = "allowed"

    @property
    def allowed(self) -> bool:
        return self.kind is DecisionKind.ALLOW

    @property
    def need_confirm(self) -> bool:
        return self.kind is DecisionKind.NEED_CONFIRM

    @property
    def rejected(self) -> bool:
        return self.kind is DecisionKind.REJECT


class Policy:
    def __init__(
        self,
        confirm_risk: RiskLevel = RiskLevel.L2,
        *,
        driving_speed_kmh: float = DRIVING_SPEED_KMH,
    ) -> None:
        self.confirm_risk = confirm_risk
        self.driving_speed_kmh = driving_speed_kmh

    def check(self, spec: ToolSpec, args: Any, state: VehicleState) -> Decision:
        # 1) L3：语音永远不执行
        if spec.risk is RiskLevel.L3:
            return Decision(DecisionKind.REJECT, "这个操作不支持语音执行。", "risk_l3")

        # 2) 硬性车况约束（比「要不要确认」更强，直接拒绝）
        if spec.name == "lock_unlock_door" and (state.gear is not Gear.P or state.speed_kmh > 0):
            return Decision(
                DecisionKind.REJECT,
                "车辆未停稳（需 P 挡、车速 0），不能操作门锁。",
                "door_lock_requires_park",
            )

        if spec.name == "set_seat_heating":
            seat = _arg(args, "seat")
            level = _arg(args, "level", 0) or 0
            if seat and level > 0 and not state.seat_occupied.get(str(seat), False):
                return Decision(
                    DecisionKind.REJECT,
                    f"{_seat_name(seat)}没有乘客，不能开座椅加热。",
                    "seat_unoccupied",
                )

        # 3) 行驶中开窗：允许，但必须确认（说明原因，用户可拒绝）
        if spec.name == "open_close_window" and state.speed_kmh > self.driving_speed_kmh:
            if _arg(args, "action") == "open":
                return Decision(
                    DecisionKind.NEED_CONFIRM,
                    f"当前车速 {state.speed_kmh:.0f} km/h，开窗风噪较大，确认要打开吗？",
                    "window_while_driving",
                )

        # 4) 风险等级阈值：L2 及以上必须确认
        if spec.risk >= self.confirm_risk:
            return Decision(
                DecisionKind.NEED_CONFIRM,
                f"「{spec.description.split('。')[0]}」需要你确认后执行。",
                "risk_threshold",
            )

        return Decision(DecisionKind.ALLOW, "", "allowed")


def _arg(args: Any, name: str, default: Any = None) -> Any:
    if isinstance(args, dict):
        return args.get(name, default)
    return getattr(args, name, default)


def _seat_name(seat: Any) -> str:
    return {"driver": "主驾", "passenger": "副驾"}.get(str(seat), str(seat))
