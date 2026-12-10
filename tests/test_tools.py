from __future__ import annotations

import pytest

from cabinpilot.gateway.base import GatewayError, GatewayErrorCode, Gear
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
    gateway = MockGateway()
    gateway._state.gear = Gear.D
    gateway._state.speed_kmh = 80
    await gateway.execute("set_ac", {"zone": "driver", "celsius": 23})
    assert gateway.audit[-1]["gear"] == "D"
    assert gateway.audit[-1]["speed_kmh"] == 80
    assert gateway.audit[-1]["ok"] is True
