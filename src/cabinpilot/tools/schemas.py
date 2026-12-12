"""工具参数 Schema。

用 pydantic 定义参数 = 校验 + JSON Schema 一次写完，不会出现「文档和校验不一致」。
`extra="forbid"` 是硬要求：模型多编一个字段就必须被拒绝，而不是被静默忽略。
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class RiskLevel(StrEnum):
    """L0 只读 / L1 舒适性 / L2 安全相关 / L3 语音不执行。"""

    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"

    @property
    def severity(self) -> int:
        return {"L0": 0, "L1": 1, "L2": 2, "L3": 3}[self.value]

    def __ge__(self, other: object) -> bool:  # type: ignore[override]
        if isinstance(other, RiskLevel):
            return self.severity >= other.severity
        return NotImplemented


class Zone(StrEnum):
    DRIVER = "driver"
    PASSENGER = "passenger"
    REAR = "rear"


class Window(StrEnum):
    DRIVER = "driver"
    PASSENGER = "passenger"
    REAR_LEFT = "rear_left"
    REAR_RIGHT = "rear_right"


class WindowAction(StrEnum):
    OPEN = "open"
    CLOSE = "close"


class LockAction(StrEnum):
    LOCK = "lock"
    UNLOCK = "unlock"


class Seat(StrEnum):
    DRIVER = "driver"
    PASSENGER = "passenger"


class _StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GetVehicleStateArgs(_StrictArgs):
    fields: list[str] | None = Field(
        default=None,
        description="要读取的字段；null 表示返回全部车况。",
    )


class SetAcTemperatureArgs(_StrictArgs):
    zone: Zone = Field(description="空调分区")
    celsius: float = Field(ge=16, le=30, description="目标温度，摄氏度")


class SetFanSpeedArgs(_StrictArgs):
    zone: Zone = Field(description="空调分区")
    level: int = Field(ge=0, le=5, description="风量 0=关，5=最大")


class SetSeatHeatingArgs(_StrictArgs):
    seat: Seat = Field(description="座椅位置")
    level: int = Field(ge=0, le=3, description="加热档位 0=关，3=最热")


class OpenCloseWindowArgs(_StrictArgs):
    window: Window = Field(description="车窗位置")
    action: WindowAction = Field(description="open 或 close")
    percent: int = Field(default=100, ge=0, le=100, description="开启百分比，close 时忽略")


class LockUnlockDoorArgs(_StrictArgs):
    action: LockAction = Field(description="lock 或 unlock")


class NavigateToArgs(_StrictArgs):
    destination: str = Field(min_length=1, max_length=64, description="目的地名称或地址")


class SearchChargingStationArgs(_StrictArgs):
    along_route: bool = Field(default=True, description="是否只搜沿途")
    min_power_kw: int = Field(default=120, ge=30, le=480, description="最低快充功率")
    limit: int = Field(default=3, ge=1, le=5, description="返回条数")


class PlayMediaArgs(_StrictArgs):
    query: str = Field(min_length=1, max_length=64, description="要播放的内容/歌手/歌单")


class AnswerFromManualArgs(_StrictArgs):
    question: str = Field(min_length=2, max_length=200, description="车主手册相关问题")
