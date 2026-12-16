"""车控边界（Python 侧协议）。

真实的最后一公里不是 REST，而是状态化、实时、安全关键的信号系统。所以
Runtime 永远通过 Gateway 接口执行，M3 换成 C++ 实现时上层零改动。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field


class Gear(StrEnum):
    P = "P"
    R = "R"
    N = "N"
    D = "D"


class GatewayErrorCode(StrEnum):
    INVALID_ARGS = "INVALID_ARGS"
    SAFETY_VIOLATION = "SAFETY_VIOLATION"
    UNSUPPORTED = "UNSUPPORTED"
    UNAVAILABLE = "UNAVAILABLE"
    TIMEOUT = "TIMEOUT"


class GatewayError(RuntimeError):
    def __init__(self, code: GatewayErrorCode, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


@dataclass
class AcState:
    celsius: float = 22.0
    fan: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"celsius": self.celsius, "fan": self.fan}


@dataclass
class VehicleState:
    speed_kmh: float = 0.0
    gear: Gear = Gear.P
    battery_pct: float = 62.0
    ac: dict[str, AcState] = field(
        default_factory=lambda: {z: AcState() for z in ("driver", "passenger", "rear")}
    )
    windows_open_pct: dict[str, int] = field(
        default_factory=lambda: {z: 0 for z in ("driver", "passenger", "rear_left", "rear_right")}
    )
    doors_locked: bool = True
    seat_heating: dict[str, int] = field(
        default_factory=lambda: {z: 0 for z in ("driver", "passenger")}
    )
    seat_occupied: dict[str, bool] = field(
        default_factory=lambda: {"driver": True, "passenger": False}
    )
    nav_destination: str | None = None
    now_playing: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "speed_kmh": self.speed_kmh,
            "gear": str(self.gear),
            "battery_pct": self.battery_pct,
            "ac": {k: v.to_dict() for k, v in self.ac.items()},
            "windows_open_pct": dict(self.windows_open_pct),
            "doors_locked": self.doors_locked,
            "seat_heating": dict(self.seat_heating),
            "seat_occupied": dict(self.seat_occupied),
            "nav_destination": self.nav_destination,
            "now_playing": self.now_playing,
        }


class GatewayResponse(BaseModel):
    ok: bool = True
    data: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class Gateway(Protocol):
    async def execute(self, command: str, args: dict[str, Any]) -> dict[str, Any]:
        """成功返回结构化 data；失败抛 GatewayError（fail-closed）。"""
        ...

    async def snapshot(self, purpose: str = "snapshot") -> VehicleState:
        ...
