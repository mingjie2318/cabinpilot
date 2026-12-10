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
