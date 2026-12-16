from __future__ import annotations

import pytest

from cabinpilot.gateway.base import GatewayError, GatewayErrorCode, Gear, VehicleState
from cabinpilot.gateway.mock import MockGateway
from cabinpilot.tools.registry import ToolArgError, ToolError, ToolNotFound
from cabinpilot.tools.schemas import RiskLevel
from cabinpilot.tools.vehicle import build_registry, vehicle_tools


def test_register_duplicate_rejected():
    registry = build_registry()
    with pytest.raises(ToolError):
        registry.register(vehicle_tools()[0])


def test_unknown_tool():
    registry = build_registry()
    with pytest.raises(ToolNotFound):
        registry.get("open_door")


def test_validate_rejects_out_of_range():
    registry = build_registry()
    with pytest.raises(ToolArgError) as exc:
        registry.validate("set_ac_temperature", {"zone": "driver", "celsius": 15})
    assert "celsius" in str(exc.value)


def test_validate_rejects_extra_fields():
    """模型多编一个字段必须被拒绝，不能被静默忽略。"""
    registry = build_registry()
    with pytest.raises(ToolArgError):
        registry.validate(
            "set_ac_temperature", {"zone": "driver", "celsius": 24, "speed": 120}
        )


def test_validate_rejects_bad_enum():
    registry = build_registry()
    with pytest.raises(ToolArgError):
        registry.validate("set_ac_temperature", {"zone": "trunk", "celsius": 24})


def test_openai_schema_shape():
    schema = build_registry().specs()[1].openai_schema()
    fn = schema["function"]
    assert fn["name"] == "set_ac_temperature"
    assert fn["parameters"]["properties"]["celsius"]["minimum"] == 16
    assert fn["parameters"]["properties"]["celsius"]["maximum"] == 30
    assert "title" not in fn["parameters"]


def test_risk_level_ordering():
    assert RiskLevel.L2 >= RiskLevel.L1
    assert not (RiskLevel.L0 >= RiskLevel.L2)


async def test_gateway_sets_state():
    gateway = MockGateway()
    await gateway.execute("set_ac", {"zone": "driver", "celsius": 24})
    state = await gateway.snapshot()
    assert state.ac["driver"].celsius == 24
    assert state.ac["driver"].fan == 1


async def test_mock_gateway_snapshot_accepts_purpose():
    gateway = MockGateway()
    state = await gateway.snapshot(purpose="policy_check")
    assert state.ac["driver"].celsius == 22


async def test_gateway_rejects_out_of_range_as_second_line_of_defense():
    gateway = MockGateway()
    with pytest.raises(GatewayError) as exc:
        await gateway.execute("set_ac", {"zone": "driver", "celsius": 40})
    assert exc.value.code is GatewayErrorCode.SAFETY_VIOLATION


async def test_gateway_rejects_unknown_command():
    gateway = MockGateway()
    with pytest.raises(GatewayError) as exc:
        await gateway.execute("launch_rocket", {})
    assert exc.value.code is GatewayErrorCode.UNSUPPORTED


async def test_gateway_audit_records_gear_and_speed():
    gateway = MockGateway(VehicleState(gear=Gear.D, speed_kmh=80))
    await gateway.execute("set_ac", {"zone": "driver", "celsius": 23})
    assert gateway.audit[-1]["gear"] == "D"
    assert gateway.audit[-1]["speed_kmh"] == 80
    assert gateway.audit[-1]["ok"] is True


# ------------------------------------------------ M2: 10 个工具 + 网关第二道防线
def test_ten_tools_with_complete_metadata():
    specs = build_registry().specs()
    assert len(specs) == 10
    assert {s.name for s in specs} == {
        "get_vehicle_state",
        "set_ac_temperature",
        "set_fan_speed",
        "set_seat_heating",
        "open_close_window",
        "lock_unlock_door",
        "navigate_to",
        "search_charging_station",
        "play_media",
        "answer_from_manual",
    }
    for spec in specs:
        assert spec.description, f"{spec.name} 缺描述"
        schema = spec.openai_schema()["function"]
        assert schema["parameters"]["type"] == "object"
        assert set(schema["parameters"].get("properties", {})) == set(
            spec.args_model.model_fields
        )
        assert spec.risk in ("L0", "L1", "L2", "L3")


def test_read_only_tools_have_no_side_effects():
    registry = build_registry()
    for name in ("get_vehicle_state", "search_charging_station", "answer_from_manual"):
        assert registry.get(name).side_effect is False
    for name in ("open_close_window", "lock_unlock_door", "set_ac_temperature"):
        assert registry.get(name).side_effect is True


async def test_gateway_caps_window_open_while_driving():
    """即使上层校验被绕过，网关也不会按 100% 开窗。"""
    gateway = MockGateway(VehicleState(speed_kmh=80.0, gear=Gear.D))
    with pytest.raises(GatewayError) as exc:
        await gateway.execute(
            "set_window", {"window": "driver", "action": "open", "percent": 100}
        )
    assert exc.value.code is GatewayErrorCode.SAFETY_VIOLATION
    assert (await gateway.snapshot()).windows_open_pct["driver"] == 0


async def test_gateway_seat_heating_requires_occupant():
    gateway = MockGateway()
    with pytest.raises(GatewayError) as exc:
        await gateway.execute("set_seat_heating", {"seat": "passenger", "level": 2})
    assert exc.value.code is GatewayErrorCode.SAFETY_VIOLATION
    assert (await gateway.snapshot()).seat_heating["passenger"] == 0


async def test_gateway_door_lock_requires_park():
    gateway = MockGateway(VehicleState(speed_kmh=30.0, gear=Gear.D))
    with pytest.raises(GatewayError) as exc:
        await gateway.execute("set_door_lock", {"action": "unlock"})
    assert exc.value.code is GatewayErrorCode.SAFETY_VIOLATION
    assert (await gateway.snapshot()).doors_locked is True


async def test_gateway_navigate_and_charging_search():
    gateway = MockGateway()
    nav = await gateway.execute("navigate", {"destination": "虹桥机场"})
    assert nav["destination"] == "虹桥机场"
    assert (await gateway.snapshot()).nav_destination == "虹桥机场"

    charging = await gateway.execute(
        "search_charging", {"along_route": True, "min_power_kw": 200}
    )
    assert charging["count"] == 1
    assert charging["stations"][0]["power_kw"] >= 200


async def test_gateway_play_media_and_manual():
    gateway = MockGateway()
    await gateway.execute("play_media", {"query": "周杰伦"})
    assert (await gateway.snapshot()).now_playing == "周杰伦"

    manual = await gateway.execute("manual_search", {"question": "黄色故障灯"})
    assert manual["citations"][0]["section"] == "3.2"
