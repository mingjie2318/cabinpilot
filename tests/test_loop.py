from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from cabinpilot.gateway.base import GatewayError, GatewayErrorCode
from cabinpilot.gateway.mock import MockGateway
from cabinpilot.llm.base import ModelResponse, ToolCall
from cabinpilot.llm.mock import RuleLLM, ScriptedLLM
from cabinpilot.runtime.budget import Budget
from cabinpilot.runtime.events import EventStream, EventType, MemorySink
from cabinpilot.runtime.loop import AgentRuntime
from cabinpilot.runtime.state import RunState
from cabinpilot.tools.registry import ToolRegistry, ToolSpec
from cabinpilot.tools.vehicle import build_registry
from pydantic import BaseModel

SCRIPT = Path(__file__).resolve().parents[1] / "config" / "mock" / "demo.yaml"


def build_runtime(responses, *, budget: Budget | None = None, gateway=None, tools=None):
    sink = MemorySink()
    runtime = AgentRuntime(
        llm=ScriptedLLM(responses),
        tools=tools or build_registry(),
        gateway=gateway or MockGateway(),
        budget=budget or Budget(),
    )
    return runtime, sink


def stream(sink: MemorySink, run_id: str = "r-test") -> EventStream:
    return EventStream(run_id, [sink])


async def test_tool_call_then_answer_completes():
    gateway = MockGateway()
    runtime, sink = build_runtime(
        [
            ModelResponse(tool_calls=[ToolCall(id="c1", name="set_ac_temperature",
                                               args={"zone": "driver", "celsius": 24})]),
            ModelResponse(text="主驾已调到 24°C。"),
        ],
        gateway=gateway,
    )
    result = await runtime.run("把空调调到24度", stream=stream(sink))

    assert result.state is RunState.COMPLETED
    assert result.answer == "主驾已调到 24°C。"
    assert (await gateway.snapshot()).ac["driver"].celsius == 24
    assert result.steps == 2
    assert EventType.TOOL_RESULT in sink.types()
    assert result.tool_results[0]["ok"] is True


async def test_invalid_args_rejected_without_touching_vehicle():
    """模型编了 99°C：参数校验层就要拦住，车况不能变。"""
    gateway = MockGateway()
    runtime, sink = build_runtime(
        [
            ModelResponse(tool_calls=[ToolCall(id="c1", name="set_ac_temperature",
                                               args={"zone": "driver", "celsius": 99})]),
            ModelResponse(text="抱歉，温度超出范围。"),
        ],
        gateway=gateway,
    )
    result = await runtime.run("开99度", stream=stream(sink))

    assert result.state is RunState.COMPLETED
    assert (await gateway.snapshot()).ac["driver"].celsius == 22
    assert EventType.TOOL_REJECTED in sink.types()
    assert EventType.TOOL_RESULT not in sink.types()
    assert result.tool_results[0]["code"] == "INVALID_ARGS"


async def test_budget_stops_looping_agent():
    """模型不停提工具调用时，必须在预算处熔断，而不是无限循环。"""
    looped = [
        ModelResponse(tool_calls=[ToolCall(id=f"c{i}", name="get_vehicle_state", args={})])
        for i in range(10)
    ]
    runtime, sink = build_runtime(looped, budget=Budget(max_steps=2))
    result = await runtime.run("查一下", stream=stream(sink))

    assert result.state is RunState.FAILED
    assert "预算超限" in (result.error or "")
    assert EventType.BUDGET_EXCEEDED in sink.types()
    assert result.steps == 2


async def test_gateway_error_is_reported_not_crashed():
    class FailingGateway(MockGateway):
        async def execute(self, command, args):
            raise GatewayError(GatewayErrorCode.UNAVAILABLE, "网关断开")

    runtime, sink = build_runtime(
        [
            ModelResponse(tool_calls=[ToolCall(id="c1", name="set_fan_speed",
                                               args={"zone": "driver", "level": 2})]),
            ModelResponse(text="车控暂时不可用。"),
        ],
        gateway=FailingGateway(),
    )
    result = await runtime.run("风量2档", stream=stream(sink))

    assert result.state is RunState.COMPLETED
    assert result.tool_results[0]["code"] == "UNAVAILABLE"


async def test_duplicate_tool_call_executed_only_once():
    """模型卡住反复提同一个副作用调用：一次执行，后续拒绝（振荡守卫）。"""
    gateway = MockGateway()

    def same_call(i: int) -> ModelResponse:
        return ModelResponse(
            tool_calls=[
                ToolCall(
                    id=f"c{i}", name="set_ac_temperature", args={"zone": "driver", "celsius": 24}
                )
            ]
        )

    runtime, sink = build_runtime(
        [same_call(1), same_call(2), ModelResponse(text="已完成。")], gateway=gateway
    )
    result = await runtime.run("调到24度", stream=stream(sink))

    assert result.state is RunState.COMPLETED
    assert len(gateway.audit) == 1
    codes = [e.payload.get("code") for e in sink.find(EventType.TOOL_REJECTED)]
    assert "DUPLICATE_CALL" in codes


async def test_rule_llm_answers_after_tool_result():
    """mock 模型看到工具结果后必须给最终答复，不能原样再提一次调用。"""
    from cabinpilot.llm.base import Message, Role

    llm = RuleLLM.from_yaml(SCRIPT)
    messages = [
        Message(role=Role.USER, content="风量调到2档"),
        Message(
            role=Role.TOOL,
            content='{"tool": "set_fan_speed", "ok": true, "data": {"zone": "driver", "ac": {"celsius": 24, "fan": 2}}}',
            tool_call_id="c1",
        ),
    ]
    response = await llm.chat(messages, [])
    assert response.text == "主驾风量已设为 2 档。"
    assert not response.tool_calls


async def test_tool_timeout_is_fail_closed():
    class NoArgs(BaseModel):
        pass

    async def slow(args, gateway):
        await asyncio.sleep(0.2)
        return {"unexpected": True}

    tools = ToolRegistry(
        [
            ToolSpec(
                name="slow_tool",
                description="故意慢",
                args_model=NoArgs,
                handler=slow,
                timeout_s=0.01,
            )
        ]
    )
    runtime, sink = build_runtime(
        [
            ModelResponse(tool_calls=[ToolCall(id="c1", name="slow_tool", args={})]),
            ModelResponse(text="超时了。"),
        ],
        tools=tools,
    )
    result = await runtime.run("慢一点", stream=stream(sink))
    assert result.tool_results[0]["code"] == "TIMEOUT"


async def test_rule_llm_matches_action_before_query():
    llm = RuleLLM.from_yaml(SCRIPT)
    fan = await llm.chat([_user("风量调到2档")], [])
    assert fan.tool_calls[0].name == "set_fan_speed"

    query = await llm.chat([_user("现在车里多少度")], [])
    assert query.tool_calls[0].name == "get_vehicle_state"

    fallback = await llm.chat([_user("给我讲个笑话")], [])
    assert fallback.text and not fallback.tool_calls


def _user(text: str):
    from cabinpilot.llm.base import Message, Role

    return Message(role=Role.USER, content=text)


# ------------------------------------------------------- M2: 确认流 / 会话
async def test_driving_window_needs_confirmation_then_executes():
    """车速 80 开窗：先挂起，车况不变；用户确认后才执行。"""
    from cabinpilot.gateway.base import Gear, VehicleState
    from cabinpilot.runtime.session import Session

    gateway = MockGateway(VehicleState(speed_kmh=80.0, gear=Gear.D))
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

    sink1 = MemorySink()
    first = await runtime.run(
        "打开车窗", session=session, stream=EventStream("r-1", [sink1]), run_id="r-1"
    )
    assert first.state is RunState.WAITING_CONFIRMATION
    assert first.needs_confirmation
    assert first.pending and first.pending["rule"] == "window_while_driving"
    assert gateway.audit == [], "未确认前不能有任何执行"

    sink2 = MemorySink()
    second = await runtime.run(
        "确认", session=session, stream=EventStream("r-2", [sink2]), run_id="r-2"
    )
    assert second.state is RunState.COMPLETED
    assert (await gateway.snapshot()).windows_open_pct["driver"] == 30
    assert EventType.CONFIRM_REQUESTED in sink1.types()
    assert sink2.find(EventType.CONFIRM_RESOLVED)[0].payload["approved"] is True


async def test_cancel_never_executes():
    from cabinpilot.gateway.base import Gear, VehicleState
    from cabinpilot.runtime.session import Session

    gateway = MockGateway(VehicleState(speed_kmh=80.0, gear=Gear.D))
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
            )
        ]
    )
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=gateway)
    session = Session.new()

    await runtime.run("打开车窗", session=session, stream=EventStream("r-1", [MemorySink()]))
    result = await runtime.run(
        "算了，不用了", session=session, stream=EventStream("r-2", [MemorySink()])
    )

    assert result.state is RunState.COMPLETED
    assert result.answer == "已取消，没有执行。"
    assert gateway.audit == []
    assert not session.has_pending


async def test_confirmation_reevaluates_policy_on_current_state():
    """确认前是 P 挡，确认时已挂 D 挡：策略重跑后必须拒绝。"""
    from cabinpilot.gateway.base import Gear
    from cabinpilot.runtime.session import Session

    gateway = MockGateway()  # P 挡、车速 0
    llm = ScriptedLLM(
        [
            ModelResponse(
                tool_calls=[ToolCall(id="c1", name="lock_unlock_door", args={"action": "unlock"})]
            ),
            ModelResponse(text="车辆未停稳，不能解锁。"),
        ]
    )
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=gateway)
    session = Session.new()

    first = await runtime.run(
        "解锁车门", session=session, stream=EventStream("r-1", [MemorySink()])
    )
    assert first.state is RunState.WAITING_CONFIRMATION

    gateway.preset(gear=Gear.D, speed_kmh=30.0)  # 用户确认前车动了
    second = await runtime.run(
        "确认", session=session, stream=EventStream("r-2", [MemorySink()])
    )

    assert (await gateway.snapshot()).doors_locked is True
    assert gateway.audit == []
    assert second.tool_results[0]["code"] == "POLICY_DENIED"


async def test_topic_change_drops_pending_without_executing():
    from cabinpilot.gateway.base import Gear, VehicleState
    from cabinpilot.runtime.session import Session

    gateway = MockGateway(VehicleState(speed_kmh=80.0, gear=Gear.D))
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
            ModelResponse(text="周末可能下雨。"),
        ]
    )
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=gateway)
    session = Session.new()

    await runtime.run("打开车窗", session=session, stream=EventStream("r-1", [MemorySink()]))
    sink = MemorySink()
    await runtime.run("周末天气怎么样", session=session, stream=EventStream("r-2", [sink]))

    resolved = sink.find(EventType.CONFIRM_RESOLVED)
    assert resolved and resolved[0].payload["approved"] is False
    assert gateway.audit == []


async def test_multi_turn_slot_inheritance_in_one_session():
    """「副驾也一样」要能继承上一轮的 24°C（跨 Run 的 Session 上下文）。"""
    from cabinpilot.runtime.session import Session

    gateway = MockGateway()
    llm = RuleLLM.from_yaml(SCRIPT)
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=gateway)
    session = Session.new()

    await runtime.run("把空调调到24度", session=session, stream=EventStream("r-1", [MemorySink()]))
    await runtime.run("副驾也一样", session=session, stream=EventStream("r-2", [MemorySink()]))

    state = await gateway.snapshot()
    assert state.ac["driver"].celsius == 24
    assert state.ac["passenger"].celsius == 24
    # 槽位记忆可用于 UI / 断点恢复
    assert session.slots["set_ac_temperature"]["zone"] == "passenger"


async def test_policy_denial_reaches_model_and_user():
    from cabinpilot.gateway.base import Gear, VehicleState

    gateway = MockGateway(VehicleState(speed_kmh=80.0, gear=Gear.D))
    llm = ScriptedLLM(
        [
            ModelResponse(
                tool_calls=[ToolCall(id="c1", name="lock_unlock_door", args={"action": "lock"})]
            ),
            ModelResponse(text="行驶中不能操作门锁，请先停车。"),
        ]
    )
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=gateway)
    sink = MemorySink()
    result = await runtime.run("锁车", stream=EventStream("r-1", [sink]))

    rejected = sink.find(EventType.TOOL_REJECTED)[0]
    assert rejected.payload["code"] == "POLICY_DENIED"
    assert rejected.payload["rule"] == "door_lock_requires_park"
    assert result.answer == "行驶中不能操作门锁，请先停车。"
    # 拒绝原因会回灌给模型（它能向用户解释，而不是静默失败）
    assert "POLICY_DENIED" in "\n".join(m.content or "" for m in llm.calls[-1])


# ---------------------------------------------------------------- M1: 上下文 / artifact
async def test_big_tool_result_is_externalized_to_artifact(tmp_path):
    class BigArgs(BaseModel):
        pass

    async def big(args, gateway):
        return {"blob": "x" * 5000}

    tools = ToolRegistry(
        [
            ToolSpec(
                name="big_tool",
                description="返回大结果",
                args_model=BigArgs,
                handler=big,
            )
        ]
    )
    llm = ScriptedLLM(
        [
            ModelResponse(tool_calls=[ToolCall(id="c1", name="big_tool", args={})]),
            ModelResponse(text="已处理。"),
        ]
    )
    runtime = AgentRuntime(
        llm=llm,
        tools=tools,
        gateway=MockGateway(),
        artifacts_dir=tmp_path,
        tool_result_max_chars=500,
    )
    sink = MemorySink()
    result = await runtime.run("查大东西", stream=EventStream("r-1", [sink]), run_id="r-1")

    assert result.state is RunState.COMPLETED
    written = sink.find(EventType.ARTIFACT_WRITTEN)
    assert len(written) == 1
    artifact_id = written[0].payload["artifact_id"]
    assert list((tmp_path / "r-1").glob("*.json"))

    # 模型第二轮看到的上下文里只有 artifact 引用，没有 5000 字原始结果
    second_call = "\n".join(m.content or "" for m in llm.calls[-1])
    assert artifact_id in second_call
    assert "x" * 5000 not in second_call


async def test_model_sees_structured_task_state(tmp_path):
    """工具执行后，结构化状态（已执行）会出现在下一轮上下文里。"""
    llm = ScriptedLLM(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="set_ac_temperature",
                        args={"zone": "driver", "celsius": 24},
                    )
                ]
            ),
            ModelResponse(text="主驾已调到 24°C。"),
        ]
    )
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=MockGateway())
    await runtime.run("调到24度", stream=EventStream("r-1", [MemorySink()]), run_id="r-1")

    pack = llm.calls[-1]
    assert pack[1].content.startswith("【任务状态】")
    assert "已执行：set_ac_temperature" in pack[1].content


async def test_trace_has_context_and_schema_version():
    llm = ScriptedLLM([ModelResponse(text="好的。")])
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=MockGateway())
    sink = MemorySink()
    await runtime.run("你好", stream=EventStream("r-1", [sink]), run_id="r-1")

    started = sink.find(EventType.RUN_STARTED)[0]
    assert started.payload["tool_schema_version"].startswith("ts-")
    assert started.payload["prompt_version"] == "p0"

    context_events = sink.find(EventType.CONTEXT_BUILT)
    assert len(context_events) == 1
    payload = context_events[0].payload
    assert payload["context_tokens"] > 0
    assert payload["layers"]["system"] > 0
    assert payload["over_budget"] is False


# --------------------------------------------- M7: 批量确认 / 崩溃不能被兜底吞掉
async def test_batch_with_two_confirmations_requires_two_confirmations():
    """M7 发现的 bug：确认完第一个调用后，already_confirmed 不能传染给剩余的调用。"""
    from cabinpilot.runtime.session import Session

    from cabinpilot.gateway.base import VehicleState

    gateway = MockGateway(VehicleState(doors_locked=False))  # P 挡：开窗走风险阈值确认，锁车也需确认
    llm = ScriptedLLM(
        [
            ModelResponse(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="open_close_window",
                        args={"window": "driver", "action": "open", "percent": 30},
                    ),
                    ToolCall(id="c2", name="lock_unlock_door", args={"action": "lock"}),
                ]
            ),
            ModelResponse(text="都办好了。"),
        ]
    )
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=gateway)
    session = Session.new()

    first = await runtime.run("打开车窗并锁车", session=session, stream=EventStream("r-1", [MemorySink()]))
    assert first.state is RunState.WAITING_CONFIRMATION

    second = await runtime.run("确认", session=session, stream=EventStream("r-2", [MemorySink()]))
    state = await gateway.snapshot()
    assert state.windows_open_pct["driver"] == 30, "第一个调用应已执行"
    assert second.state is RunState.WAITING_CONFIRMATION, "第二个调用仍需单独确认"
    assert second.pending and second.pending["tool"] == "lock_unlock_door"
    assert state.doors_locked is False, "锁车还没确认，不能执行"

    third = await runtime.run("确认", session=session, stream=EventStream("r-3", [MemorySink()]))
    assert third.state is RunState.COMPLETED
    assert (await gateway.snapshot()).doors_locked is True, "第二次确认后才上锁"


async def test_simulated_crash_is_not_swallowed(tmp_path):
    """模拟硬崩溃必须穿透 Runtime 的兜底，否则恢复测试就测不到东西。"""
    from cabinpilot.runtime.loop import SimulatedCrash
    from cabinpilot.runtime.store import Store

    store = Store(tmp_path / "crash.db")
    runtime = AgentRuntime(
        llm=ScriptedLLM(
            [
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="set_ac_temperature",
                            args={"zone": "driver", "celsius": 24},
                        )
                    ]
                )
            ]
        ),
        tools=build_registry(),
        gateway=MockGateway(),
        store=store,
        crash_plan=("after-intent", 0),
        crash_raises=True,
    )
    with pytest.raises(SimulatedCrash):
        await runtime.run("调24度", stream=EventStream("r-1", [MemorySink()]), run_id="r-1")
    # intent 已落库、结果未写 —— 正是恢复路径要处理的现场
    assert len(store.in_flight_calls("r-1")) == 1
    store.close()
