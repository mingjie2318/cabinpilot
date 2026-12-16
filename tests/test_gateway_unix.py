from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from cabinpilot.gateway.base import GatewayError, GatewayErrorCode, Gear, VehicleState
from cabinpilot.gateway.client import UnixSocketGateway
from cabinpilot.gateway.mock import MockGateway
from cabinpilot.llm.base import ModelResponse, ToolCall
from cabinpilot.llm.mock import ScriptedLLM
from cabinpilot.runtime.events import EventStream, MemorySink
from cabinpilot.runtime.loop import AgentRuntime
from cabinpilot.runtime.session import Session
from cabinpilot.runtime.state import RunState
from cabinpilot.tools.vehicle import build_registry

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "gateway" / "build" / "cabinpilot-gateway"


@pytest.fixture(scope="session")
def gateway_binary() -> Path:
    if not BIN.exists():
        subprocess.run(
            ["make", "-C", str(ROOT / "gateway")], check=True, capture_output=True, timeout=180
        )
    if not BIN.exists():
        pytest.skip("网关未编译（先执行 make gateway）")
    return BIN


@pytest.fixture
def gateway_factory(gateway_binary: Path):
    # Unix socket 路径有 104 字节上限，pytest tmp_path 太长，这里用 /tmp 下的短目录
    workdir = Path(tempfile.mkdtemp(prefix="cp-gw-", dir="/tmp"))
    procs: list[subprocess.Popen] = []

    def start(*extra: str) -> tuple[Path, subprocess.Popen]:
        socket = workdir / f"gw{len(procs)}.sock"
        proc = subprocess.Popen(
            [str(gateway_binary), "--socket", str(socket), *extra],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        procs.append(proc)
        deadline = time.time() + 5
        while time.time() < deadline:
            if socket.exists():
                return socket, proc
            if proc.poll() is not None:
                stderr = proc.stderr.read().decode() if proc.stderr else ""
                raise RuntimeError(f"网关启动即退出: {stderr}")
            time.sleep(0.02)
        raise RuntimeError("网关启动超时")

    yield start

    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- 协议往返
async def test_roundtrip_state_and_command(gateway_factory):
    socket, _ = gateway_factory()
    gateway = UnixSocketGateway(socket, timeout_s=2.0)
    try:
        state = await gateway.snapshot()
        assert state.gear is Gear.P
        assert state.ac["driver"].celsius == 22.0
        assert state.seat_occupied == {"driver": True, "passenger": False}

        data = await gateway.execute("set_ac", {"zone": "driver", "celsius": 24})
        assert data["ac"]["celsius"] == 24.0

        state = await gateway.snapshot()
        assert state.ac["driver"].celsius == 24.0
        assert state.ac["driver"].fan == 1
    finally:
        await gateway.close()


async def test_unix_audit_labels_snapshot_and_execute_purposes(gateway_factory):
    socket, proc = gateway_factory("--verbose")
    gateway = UnixSocketGateway(socket, timeout_s=2.0)
    try:
        await gateway.snapshot(purpose="policy_check")
        await gateway.execute("set_ac", {"zone": "driver", "celsius": 24})
        await gateway.snapshot(purpose="cli_result")
    finally:
        await gateway.close()
        proc.terminate()
        _, stderr = proc.communicate(timeout=5)

    lines = [json.loads(line) for line in stderr.decode("utf-8").splitlines() if line.strip()]
    purposes = {(line["purpose"], line["cmd"]) for line in lines}
    assert ("policy_check", "get_state") in purposes
    assert ("tool_execute", "set_ac") in purposes
    assert ("cli_result", "get_state") in purposes


async def test_utf8_roundtrip(gateway_factory):
    """协议必须是 UTF-8 安全的：中文参数与中文响应都不能坏。"""
    socket, _ = gateway_factory()
    gateway = UnixSocketGateway(socket, timeout_s=2.0)
    try:
        data = await gateway.execute(
            "search_charging", {"along_route": True, "min_power_kw": 200, "limit": 2}
        )
        assert data["stations"][0]["name"] == "虹桥枢纽超充站"
        await gateway.execute("navigate", {"destination": "虹桥机场"})
        assert (await gateway.snapshot()).nav_destination == "虹桥机场"
    finally:
        await gateway.close()


async def test_gateway_is_second_line_of_defense(gateway_factory):
    socket, _ = gateway_factory()
    gateway = UnixSocketGateway(socket, timeout_s=2.0)
    try:
        with pytest.raises(GatewayError) as exc:
            await gateway.execute("set_ac", {"zone": "driver", "celsius": 40})
        assert exc.value.code is GatewayErrorCode.SAFETY_VIOLATION

        with pytest.raises(GatewayError) as exc:
            await gateway.execute("launch_rocket", {})
        assert exc.value.code is GatewayErrorCode.UNSUPPORTED

        with pytest.raises(GatewayError) as exc:
            await gateway.execute("set_ac", {"zone": "trunk", "celsius": 24})
        assert exc.value.code is GatewayErrorCode.INVALID_ARGS
    finally:
        await gateway.close()


async def test_window_cap_while_driving(gateway_factory):
    socket, _ = gateway_factory()
    gateway = UnixSocketGateway(socket, timeout_s=2.0)
    try:
        await gateway.preset(speed_kmh=80, gear=Gear.D)
        with pytest.raises(GatewayError) as exc:
            await gateway.execute(
                "set_window", {"window": "driver", "action": "open", "percent": 100}
            )
        assert exc.value.code is GatewayErrorCode.SAFETY_VIOLATION
        assert (await gateway.snapshot()).windows_open_pct["driver"] == 0
    finally:
        await gateway.close()


async def test_preset_can_be_disabled(gateway_factory):
    socket, _ = gateway_factory("--no-preset")
    gateway = UnixSocketGateway(socket, timeout_s=2.0)
    try:
        with pytest.raises(GatewayError) as exc:
            await gateway.preset(speed_kmh=80)
        assert exc.value.code is GatewayErrorCode.UNSUPPORTED
    finally:
        await gateway.close()


async def test_malformed_json_is_rejected(gateway_factory):
    """坏输入必须 fail-closed，而不是让网关崩掉。"""
    socket, _ = gateway_factory()
    reader, writer = await asyncio.open_unix_connection(str(socket))
    try:
        writer.write(b"this is not json\n")
        await writer.drain()
        response = json.loads(await asyncio.wait_for(reader.readline(), timeout=2))
        assert response["ok"] is False
        assert response["code"] == "INVALID_ARGS"

        # 网关还能继续服务
        writer.write(b'{"id":"c-2","cmd":"get_state","args":{}}\n')
        await writer.drain()
        response = json.loads(await asyncio.wait_for(reader.readline(), timeout=2))
        assert response["ok"] is True
        assert response["data"]["gear"] == "P"
    finally:
        writer.close()


# ---------------------------------------------------------------- 故障注入
async def test_fault_timeout_surfaces_as_gateway_error(gateway_factory):
    socket, _ = gateway_factory("--fault-on", "set_ac", "--fault-kind", "timeout")
    gateway = UnixSocketGateway(socket, timeout_s=0.5)
    try:
        with pytest.raises(GatewayError) as exc:
            await gateway.execute("set_ac", {"zone": "driver", "celsius": 24})
        assert exc.value.code is GatewayErrorCode.TIMEOUT
    finally:
        await gateway.close()


async def test_fault_disconnect_surfaces_as_unavailable(gateway_factory):
    socket, _ = gateway_factory("--fault-on", "set_fan", "--fault-kind", "disconnect")
    gateway = UnixSocketGateway(socket, timeout_s=2.0)
    try:
        with pytest.raises(GatewayError) as exc:
            await gateway.execute("set_fan", {"zone": "driver", "level": 2})
        assert exc.value.code is GatewayErrorCode.UNAVAILABLE
    finally:
        await gateway.close()


async def test_fault_error_code_is_passed_through(gateway_factory):
    socket, _ = gateway_factory("--fault-on", "navigate", "--fault-kind", "error")
    gateway = UnixSocketGateway(socket, timeout_s=2.0)
    try:
        with pytest.raises(GatewayError) as exc:
            await gateway.execute("navigate", {"destination": "虹桥机场"})
        assert exc.value.code is GatewayErrorCode.UNAVAILABLE
        assert "注入故障" in exc.value.message
    finally:
        await gateway.close()


async def test_dead_gateway_fails_fast_not_hangs(gateway_factory):
    socket, proc = gateway_factory()
    gateway = UnixSocketGateway(socket, timeout_s=1.0)
    proc.kill()
    proc.wait()
    try:
        with pytest.raises(GatewayError) as exc:
            await gateway.execute("get_state", {})
        assert exc.value.code is GatewayErrorCode.UNAVAILABLE
    finally:
        await gateway.close()


# ---------------------------------------------------------------- 端到端
async def test_runtime_runs_same_flow_over_cpp_gateway(gateway_factory):
    """同一套 Runtime/Policy/工具，只换 transport：确认后由 C++ 网关执行。"""
    socket, _ = gateway_factory()
    gateway = UnixSocketGateway(socket, timeout_s=2.0)
    await gateway.preset(speed_kmh=80, gear=Gear.D)
    try:
        llm = ScriptedLLM(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="open_close_window",
                            args={"window": "driver", "action": "open", "percent": 30},
                        )
                    ]
                ),
                ModelResponse(text="主驾车窗已打开 30%。"),
            ]
        )
        runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=gateway)
        session = Session.new()

        first = await runtime.run(
            "打开车窗", session=session, stream=EventStream("r-1", [MemorySink()])
        )
        assert first.state is RunState.WAITING_CONFIRMATION
        assert (await gateway.snapshot()).windows_open_pct["driver"] == 0

        second = await runtime.run(
            "确认", session=session, stream=EventStream("r-2", [MemorySink()])
        )
        assert second.state is RunState.COMPLETED
        assert (await gateway.snapshot()).windows_open_pct["driver"] == 30
    finally:
        await gateway.close()


async def test_mock_and_cpp_gateway_agree_on_semantics(gateway_factory):
    """两套实现（进程内 mock / C++ 进程）对同一条命令必须给同样的结论。"""
    socket, _ = gateway_factory()
    unix = UnixSocketGateway(socket, timeout_s=2.0)
    mock = MockGateway(VehicleState(speed_kmh=80.0, gear=Gear.D))
    try:
        await unix.preset(speed_kmh=80, gear=Gear.D)
        for command, args in [
            ("set_ac", {"zone": "driver", "celsius": 40}),
            ("set_window", {"window": "driver", "action": "open", "percent": 100}),
            ("set_seat_heating", {"seat": "passenger", "level": 2}),
            ("set_door_lock", {"action": "unlock"}),
            ("unknown_cmd", {}),
        ]:
            with pytest.raises(GatewayError) as mock_error:
                await mock.execute(command, args)
            with pytest.raises(GatewayError) as unix_error:
                await unix.execute(command, args)
            assert mock_error.value.code is unix_error.value.code, command
    finally:
        await unix.close()
