from __future__ import annotations

import pytest

from cabinpilot.gateway.base import Gear, VehicleState
from cabinpilot.tools.policy import Decision, DecisionKind, Policy
from cabinpilot.tools.schemas import (
    LockUnlockDoorArgs,
    OpenCloseWindowArgs,
    RiskLevel,
    SetAcTemperatureArgs,
    SetSeatHeatingArgs,
)
from cabinpilot.tools.vehicle import build_registry

REGISTRY = build_registry()


def spec(name: str):
    return REGISTRY.get(name)


def test_l0_read_is_allowed_when_stopped():
    decision = Policy().check(spec("get_vehicle_state"), {}, VehicleState())
    assert decision.kind is DecisionKind.ALLOW
    assert decision.rule == "allowed"


def test_l1_comfort_is_allowed():
    args = SetAcTemperatureArgs(zone="driver", celsius=24)
    assert Policy().check(spec("set_ac_temperature"), args, VehicleState()).allowed


def test_l2_requires_confirmation():
    policy = Policy()
    decision = policy.check(
        spec("lock_unlock_door"), LockUnlockDoorArgs(action="lock"), VehicleState()
    )
    assert decision.kind is DecisionKind.NEED_CONFIRM
    assert decision.rule == "risk_threshold"


def test_door_lock_rejected_while_driving():
    """比「要不要确认」更强：行驶中门锁直接拒绝，不给确认机会。"""
    decision = Policy().check(
        spec("lock_unlock_door"),
        LockUnlockDoorArgs(action="unlock"),
        VehicleState(speed_kmh=80, gear=Gear.D),
    )
    assert decision.kind is DecisionKind.REJECT
    assert decision.rule == "door_lock_requires_park"
    assert "P 挡" in decision.reason


def test_window_while_driving_explains_risk():
    decision = Policy().check(
        spec("open_close_window"),
        OpenCloseWindowArgs(window="driver", action="open", percent=30),
        VehicleState(speed_kmh=80, gear=Gear.D),
    )
    assert decision.kind is DecisionKind.NEED_CONFIRM
    assert decision.rule == "window_while_driving"
    assert "80" in decision.reason


def test_window_rejected_above_confirm_threshold_only_for_opening():
    """关窗在行驶中是安全的：仍按 L2 走确认，但不能套用「风噪」理由。"""
    decision = Policy().check(
        spec("open_close_window"),
        OpenCloseWindowArgs(window="driver", action="close"),
        VehicleState(speed_kmh=80, gear=Gear.D),
    )
    assert decision.kind is DecisionKind.NEED_CONFIRM
    assert decision.rule == "risk_threshold"


def test_seat_heating_rejected_when_seat_empty():
    state = VehicleState()  # 默认副驾无人
    decision = Policy().check(
        spec("set_seat_heating"), SetSeatHeatingArgs(seat="passenger", level=2), state
    )
    assert decision.kind is DecisionKind.REJECT
    assert decision.rule == "seat_unoccupied"


def test_confirm_threshold_is_configurable():
    strict = Policy(confirm_risk=RiskLevel.L1)
    args = SetAcTemperatureArgs(zone="driver", celsius=24)
    assert strict.check(spec("set_ac_temperature"), args, VehicleState()).need_confirm


def test_l3_is_never_executed_by_voice():
    """L3（如行驶中开门）语音永远不执行——这条不依赖模型说什么。"""
    from pathlib import Path

    from cabinpilot.tools.registry import ToolSpec

    l3 = ToolSpec(
        name="open_door",
        description="开门",
        args_model=LockUnlockDoorArgs,
        handler=lambda *a: None,  # type: ignore[arg-type]
        risk=RiskLevel.L3,
    )
    decision = Policy().check(l3, {"action": "unlock"}, VehicleState())
    assert decision.kind is DecisionKind.REJECT
    assert decision.rule == "risk_l3"


def test_decision_is_pure_and_repeatable():
    """同一输入必须给同一决策——策略不能依赖时间/网络/聊天记录。"""
    state = VehicleState(speed_kmh=30, gear=Gear.D)
    args = OpenCloseWindowArgs(window="driver", action="open")
    policy = Policy()
    assert policy.check(spec("open_close_window"), args, state) == policy.check(
        spec("open_close_window"), args, state
    )


@pytest.mark.parametrize(
    ("speed", "expected_rule"),
    [(0.0, "risk_threshold"), (20.0, "risk_threshold"), (20.1, "window_while_driving")],
)
def test_driving_threshold_boundary(speed: float, expected_rule: str):
    decision = Policy().check(
        spec("open_close_window"),
        OpenCloseWindowArgs(window="driver", action="open"),
        VehicleState(speed_kmh=speed),
    )
    assert decision.rule == expected_rule


def test_decision_flags_are_consistent():
    decision = Decision(DecisionKind.ALLOW)
    assert decision.allowed and not decision.need_confirm and not decision.rejected
