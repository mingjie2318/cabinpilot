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
