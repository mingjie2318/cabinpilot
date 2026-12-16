"""进程内车控模拟器（Gateway 的 mock 实现）。

它不是「假数据」：它同样维护状态、做范围校验、拒绝非法命令、记录审计。
M3 的 C++ 网关会实现同一套语义，Python 侧只换 transport。

注意职责边界：**网关不做业务判断（要不要确认），只做状态/范围/物理约束**。
「行驶中开窗要不要确认」是 policy 的事；「行驶中最多开 30%」是网关的事。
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

DRIVING_WINDOW_MAX_PCT = 30


class MockGateway:
    def __init__(self, state: VehicleState | None = None) -> None:
        self._state = state or VehicleState()
        self.audit: list[dict[str, Any]] = []
        self._handlers: dict[str, Handler] = {
            "get_state": self._get_state,
            "set_ac": self._set_ac,
            "set_fan": self._set_fan,
            "set_seat_heating": self._set_seat_heating,
            "set_window": self._set_window,
            "set_door_lock": self._set_door_lock,
            "navigate": self._navigate,
            "search_charging": self._search_charging,
            "play_media": self._play_media,
            "manual_search": self._manual_search,
        }

    async def snapshot(self, purpose: str = "snapshot") -> VehicleState:
        return self._state

    def preset(self, **overrides: Any) -> None:
        """演示/评测用：直接设定初始车况（真实网关不支持这种旁路）。"""
        for key, value in overrides.items():
            if not hasattr(self._state, key):
                raise GatewayError(GatewayErrorCode.INVALID_ARGS, f"未知车况字段: {key}")
            setattr(self._state, key, value)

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

    # ---- 车内环境 -------------------------------------------------
    def _get_state(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        fields = args.get("fields")
        full = state.to_dict()
        if fields:
            missing = [f for f in fields if f not in full]
            if missing:
                raise GatewayError(GatewayErrorCode.INVALID_ARGS, f"未知字段: {missing}")
            return {f: full[f] for f in fields}
        return full

    def _zone(self, zone: str, table: dict[str, Any]) -> Any:
        if zone not in table:
            raise GatewayError(GatewayErrorCode.INVALID_ARGS, f"未知分区: {zone}")
        return table[zone]

    def _set_ac(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        celsius = float(args["celsius"])
        if not 16.0 <= celsius <= 30.0:
            raise GatewayError(
                GatewayErrorCode.SAFETY_VIOLATION, f"空调温度越界: {celsius}（允许 16–30）"
            )
        ac = self._zone(args["zone"], state.ac)
        ac.celsius = celsius
        ac.fan = ac.fan or 1
        return {"zone": args["zone"], "ac": ac.to_dict()}

    def _set_fan(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        level = int(args["level"])
        if not 0 <= level <= 5:
            raise GatewayError(GatewayErrorCode.SAFETY_VIOLATION, f"风量越界: {level}（允许 0–5）")
        ac = self._zone(args["zone"], state.ac)
        ac.fan = level
        return {"zone": args["zone"], "ac": ac.to_dict()}

    def _set_seat_heating(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        seat, level = args["seat"], int(args["level"])
        if seat not in state.seat_heating:
            raise GatewayError(GatewayErrorCode.INVALID_ARGS, f"未知座椅: {seat}")
        if not 0 <= level <= 3:
            raise GatewayError(GatewayErrorCode.SAFETY_VIOLATION, f"加热档位越界: {level}（0–3）")
        if level > 0 and not state.seat_occupied.get(seat, False):
            raise GatewayError(GatewayErrorCode.SAFETY_VIOLATION, f"{seat} 座椅无人乘坐，不能开加热")
        state.seat_heating[seat] = level
        return {"seat": seat, "level": level}

    # ---- 车身 -----------------------------------------------------
    def _set_window(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        window, action = args["window"], args["action"]
        self._zone(window, state.windows_open_pct)
        if action == "close":
            state.windows_open_pct[window] = 0
            return {"window": window, "open_pct": 0}

        percent = int(args.get("percent", 100))
        if not 0 <= percent <= 100:
            raise GatewayError(GatewayErrorCode.SAFETY_VIOLATION, f"开窗比例越界: {percent}")
        # 物理约束（第二道防线）：中高速开窗风噪/安全风险，限制开度。
        if state.speed_kmh > 20 and percent > DRIVING_WINDOW_MAX_PCT:
            raise GatewayError(
                GatewayErrorCode.SAFETY_VIOLATION,
                f"车速 {state.speed_kmh:.0f} km/h 时最多开 {DRIVING_WINDOW_MAX_PCT}%",
            )
        state.windows_open_pct[window] = percent
        return {"window": window, "open_pct": percent}

    def _set_door_lock(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        action = args["action"]
        if action not in ("lock", "unlock"):
            raise GatewayError(GatewayErrorCode.INVALID_ARGS, f"未知锁车动作: {action}")
        if state.gear is not Gear.P or state.speed_kmh > 0:
            raise GatewayError(GatewayErrorCode.SAFETY_VIOLATION, "非 P 挡不可操作门锁")
        state.doors_locked = action == "lock"
        return {"doors_locked": state.doors_locked}

    # ---- 导航 / 充电 / 媒体 / 手册 ---------------------------------
    def _navigate(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        destination = str(args["destination"]).strip()
        if not destination:
            raise GatewayError(GatewayErrorCode.INVALID_ARGS, "目的地不能为空")
        state.nav_destination = destination
        return {"destination": destination, "eta_min": 26, "distance_km": 18.4}

    def _search_charging(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        power = int(args.get("min_power_kw", 120))
        limit = int(args.get("limit", 3))
        stations = [
            {"name": "虹桥枢纽超充站", "power_kw": 240, "distance_km": 3.2, "queue": 2},
            {"name": "申长路快充站", "power_kw": 180, "distance_km": 5.6, "queue": 0},
            {"name": "七宝万科充电站", "power_kw": 120, "distance_km": 7.1, "queue": 4},
            {"name": "社区慢充点", "power_kw": 7, "distance_km": 1.2, "queue": 0},
        ]
        matched = [s for s in stations if s["power_kw"] >= power][:limit]
        return {"stations": matched, "count": len(matched), "min_power_kw": power}

    def _play_media(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        query = str(args["query"]).strip()
        if not query:
            raise GatewayError(GatewayErrorCode.INVALID_ARGS, "播放内容不能为空")
        state.now_playing = query
        return {"now_playing": query}

    def _manual_search(self, args: dict[str, Any], state: VehicleState) -> dict[str, Any]:
        """M9 会换成真正的 RAG 检索；这里先固定返回，保证链路可测。"""
        question = str(args["question"]).strip()
        return {
            "answer": "（占位）手册检索将在 M9 接入向量检索；当前为固定答案。",
            "question": question,
            "citations": [{"doc": "CabinPilot 车主手册", "section": "3.2", "page": 27}],
        }

    # ---- 审计 -----------------------------------------------------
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
