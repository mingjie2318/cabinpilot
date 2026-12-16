"""Unix Socket 客户端：M3 起车控走真实的进程边界。

与 `MockGateway` 实现同一个 `Gateway` 协议，所以 Runtime / Policy / 工具层零改动。
区别只在传输与失败模式：真实边界会超时、会断连、会返回错误码 —— 这些在 Demo 里
必须能被演示，而不是只存在于设计文档里。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from cabinpilot.gateway.base import (
    AcState,
    GatewayError,
    GatewayErrorCode,
    Gear,
    VehicleState,
)


class UnixSocketGateway:
    def __init__(self, socket_path: str | Path, *, timeout_s: float = 5.0) -> None:
        self.socket_path = str(socket_path)
        self.timeout_s = timeout_s
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._call_id = 0
        self._lock = asyncio.Lock()

    # ---- 连接管理 ----
    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._writer is not None and not self._writer.is_closing():
            assert self._reader is not None
            return self._reader, self._writer
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.socket_path), timeout=self.timeout_s
            )
        except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
            raise GatewayError(
                GatewayErrorCode.UNAVAILABLE, f"无法连接车控网关 {self.socket_path}: {exc}"
            ) from None
        except asyncio.TimeoutError:
            raise GatewayError(GatewayErrorCode.TIMEOUT, "连接车控网关超时") from None
        self._reader, self._writer = reader, writer
        return reader, writer

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except (ConnectionError, OSError):
                pass
        self._reader = self._writer = None

    # ---- 协议 ----
    async def _rpc(
        self, command: str, args: dict[str, Any], *, purpose: str = "gateway"
    ) -> dict[str, Any]:
        async with self._lock:
            reader, writer = await self._connect()
            self._call_id += 1
            call_id = f"c-{self._call_id}"
            request = {
                "id": call_id,
                "cmd": command,
                "args": args,
                "purpose": purpose,
            }
            try:
                writer.write((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
                await writer.drain()
                raw = await asyncio.wait_for(reader.readline(), timeout=self.timeout_s)
            except asyncio.TimeoutError:
                await self.close()
                raise GatewayError(
                    GatewayErrorCode.TIMEOUT, f"网关无响应（>{self.timeout_s}s）"
                ) from None
            except (ConnectionError, OSError) as exc:
                await self.close()
                raise GatewayError(GatewayErrorCode.UNAVAILABLE, f"网关连接中断: {exc}") from None

            if not raw:
                await self.close()
                raise GatewayError(GatewayErrorCode.UNAVAILABLE, "网关关闭了连接")

            try:
                response = json.loads(raw)
            except json.JSONDecodeError:
                await self.close()
                raise GatewayError(
                    GatewayErrorCode.UNAVAILABLE, f"网关返回了非 JSON 响应: {raw[:80]!r}"
                ) from None

        if not response.get("ok", False):
            code = _error_code(response.get("code"))
            raise GatewayError(code, str(response.get("message") or response.get("code") or "网关错误"))
        data = response.get("data")
        return data if isinstance(data, dict) else {}

    # ---- Gateway 协议 ----
    async def execute(self, command: str, args: dict[str, Any]) -> dict[str, Any]:
        return await self._rpc(command, args, purpose="tool_execute")

    async def snapshot(self, purpose: str = "snapshot") -> VehicleState:
        data = await self._rpc("get_state", {}, purpose=purpose)
        return _to_vehicle_state(data)

    async def preset(self, **overrides: Any) -> None:
        """仅调试/演示：真实网关用 --no-preset 关掉这个口子。"""
        await self._rpc(
            "preset",
            {k: v.value if isinstance(v, Gear) else v for k, v in overrides.items()},
            purpose="preset",
        )


def _error_code(raw: Any) -> GatewayErrorCode:
    try:
        return GatewayErrorCode(str(raw))
    except ValueError:
        return GatewayErrorCode.UNAVAILABLE


def _to_vehicle_state(data: dict[str, Any]) -> VehicleState:
    state = VehicleState(
        speed_kmh=float(data.get("speed_kmh", 0.0)),
        gear=Gear(data.get("gear", "P")),
        battery_pct=float(data.get("battery_pct", 0.0)),
        doors_locked=bool(data.get("doors_locked", True)),
        nav_destination=data.get("nav_destination"),
        now_playing=data.get("now_playing"),
    )
    for zone, ac in (data.get("ac") or {}).items():
        state.ac[zone] = AcState(celsius=float(ac["celsius"]), fan=int(ac["fan"]))
    for name, pct in (data.get("windows_open_pct") or {}).items():
        state.windows_open_pct[name] = int(pct)
    for name, level in (data.get("seat_heating") or {}).items():
        state.seat_heating[name] = int(level)
    for name, occupied in (data.get("seat_occupied") or {}).items():
        state.seat_occupied[name] = bool(occupied)
    return state
