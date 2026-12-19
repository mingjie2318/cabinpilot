from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from cabinpilot.gateway.mock import MockGateway
from cabinpilot.llm.base import LLMError, Message, ModelResponse, Role, ToolCall, Usage
from cabinpilot.llm.mock import RuleLLM
from cabinpilot.llm.openai_client import OpenAICompatLLM
from cabinpilot.llm.router import NetworkProbe, RouterLLM
from cabinpilot.runtime.events import EventStream, EventType, MemorySink
from cabinpilot.runtime.loop import AgentRuntime
from cabinpilot.runtime.session import Session
from cabinpilot.runtime.state import RunState
from cabinpilot.tools.vehicle import build_registry

SCRIPT = Path(__file__).resolve().parents[1] / "config" / "mock" / "demo.yaml"


def completion(content=None, tool_calls=None, usage=None):
    return {
        "id": "chatcmpl-1",
        "model": "fake-model",
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls" if tool_calls else "stop",
                "message": {"role": "assistant", "content": content, "tool_calls": tool_calls or []},
            }
        ],
        "usage": usage or {"prompt_tokens": 11, "completion_tokens": 7},
    }


def make_client(handler, **kwargs) -> OpenAICompatLLM:
    transport = httpx.MockTransport(handler)
    kwargs.setdefault("max_retries", 0)  # 测试里默认不重试，重试单独测
    return OpenAICompatLLM(
        base_url="https://api.example.com/v1",
        model="fake-model",
        api_key="sk-test",
        client=httpx.AsyncClient(transport=transport),
        **kwargs,
    )


# ------------------------------------------------------------ OpenAI-compatible 客户端
async def test_parses_tool_call_and_usage():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json=completion(
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "set_ac_temperature",
                            "arguments": '{"zone": "driver", "celsius": 24}',
                        },
                    }
                ]
            ),
        )

    llm = make_client(handler)
    response = await llm.chat(
        [Message(role=Role.USER, content="调到24度")],
        tools=[{"type": "function", "function": {"name": "set_ac_temperature", "parameters": {}}}],
    )

    assert seen["url"] == "https://api.example.com/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-test"
    assert seen["body"]["tools"][0]["function"]["name"] == "set_ac_temperature"
    assert response.tool_calls[0].name == "set_ac_temperature"
    assert response.tool_calls[0].args == {"zone": "driver", "celsius": 24}
    assert response.usage.prompt_tokens == 11
    assert response.usage.completion_tokens == 7
    assert response.usage.latency_ms >= 0
    assert response.model == "fake-model"


async def test_parses_text_reply():
    llm = make_client(lambda request: httpx.Response(200, json=completion(content="好的。")))
    response = await llm.chat([Message(role=Role.USER, content="你好")], [])
    assert response.text == "好的。"
    assert response.tool_calls == []


async def test_serializes_assistant_tool_calls_and_tool_messages():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json=completion(content="ok"))

    llm = make_client(handler)
    messages = [
        Message(role=Role.SYSTEM, content="sys"),
        Message(
            role=Role.ASSISTANT,
            tool_calls=[ToolCall(id="c1", name="set_ac_temperature", args={"celsius": 24})],
        ),
        Message(role=Role.TOOL, content='{"ok": true}', tool_call_id="c1"),
    ]
    await llm.chat(messages, [])

    sent = captured["messages"]
    assert sent[1]["tool_calls"][0]["function"]["arguments"] == '{"celsius": 24}'
    assert sent[2] == {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true}'}


async def test_http_error_becomes_llm_error():
    llm = make_client(lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(LLMError, match="HTTP 500"):
        await llm.chat([Message(role=Role.USER, content="x")], [])


async def test_bad_tool_arguments_fail_closed():
    """模型返回的 arguments 不是合法 JSON：不猜，直接报错。"""
    llm = make_client(
        lambda request: httpx.Response(
            200,
            json=completion(
                tool_calls=[
                    {"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{oops"}}
                ]
            ),
        )
    )
    with pytest.raises(LLMError, match="JSON"):
        await llm.chat([Message(role=Role.USER, content="x")], [])


async def test_timeout_becomes_llm_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("too slow", request=request)

    llm = make_client(handler, timeout_s=1.0)
    with pytest.raises(LLMError, match="超时|请求失败"):
        await llm.chat([Message(role=Role.USER, content="x")], [])


async def test_sdk_retries_on_5xx_then_succeeds():
    """SDK 自带的重试/退避：5xx 重试一次后成功（手写版没有这个）。"""
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(500, text="boom", headers={"retry-after-ms": "0"})
        return httpx.Response(200, json=completion(content="ok"))

    llm = make_client(handler, max_retries=2)
    response = await llm.chat([Message(role=Role.USER, content="x")], [])
    assert response.text == "ok"
    assert attempts["n"] == 2


async def test_sdk_does_not_retry_on_4xx():
    """4xx 是请求本身错，重试没意义：只打一次。"""
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(400, json={"error": {"message": "bad request"}})

    llm = make_client(handler, max_retries=2)
    with pytest.raises(LLMError, match="HTTP 400"):
        await llm.chat([Message(role=Role.USER, content="x")], [])
    assert attempts["n"] == 1


def test_local_endpoint_works_without_api_key(monkeypatch):
    """llama.cpp 不校验 key，但 SDK 要求非空字符串 —— 缺失时用占位符，不能初始化就炸。"""
    monkeypatch.delenv("LOCAL_API_KEY", raising=False)
    llm = OpenAICompatLLM(
        base_url="http://127.0.0.1:8080/v1", model="qwen3-4b", api_key_env="LOCAL_API_KEY"
    )
    assert llm._client.api_key == "not-needed"


# ------------------------------------------------------------ 端云路由
class FakeCloud:
    model = "cloud-model"

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    async def chat(self, messages, tools) -> ModelResponse:
        self.calls += 1
        if self.fail:
            raise LLMError("云端不可用")
        return ModelResponse(text="（云端）已规划", usage=Usage(latency_ms=50.0), model=self.model)


def local_llm() -> RuleLLM:
    return RuleLLM.from_yaml(SCRIPT)


def router(cloud=None, *, online=True) -> RouterLLM:
    return RouterLLM(
        local=local_llm(),
        cloud=cloud if cloud is not None else FakeCloud(),
        online=lambda: online,
    )


async def test_simple_utterance_goes_local():
    llm = router()
    await llm.chat([Message(role=Role.USER, content="现在车里多少度")], [])
    decision = llm.drain_decisions()[-1]
    assert decision.route == "local"
    assert decision.reason == "simple_task"


async def test_complex_utterance_goes_cloud():
    llm = router()
    await llm.chat([Message(role=Role.USER, content="导航去虹桥机场，路上找个快充站")], [])
    decision = llm.drain_decisions()[-1]
    assert decision.route == "cloud"
    assert decision.reason == "complex_task"


async def test_risk_words_stay_local_even_if_long():
    """门锁/车窗相关的句子再长也留在端侧：低延迟、确定性、可回放。"""
    llm = router()
    await llm.chat(
        [Message(role=Role.USER, content="帮我把主驾车窗打开一点，顺便看看外面天气怎么样")], []
    )
    assert llm.drain_decisions()[-1].reason == "high_risk"


async def test_offline_goes_local_and_enters_cooldown():
    cloud = FakeCloud()
    llm = RouterLLM(
        local=local_llm(), cloud=cloud, online=lambda: False, offline_cooldown_s=30.0,
        clock=lambda: 0.0,
    )
    await llm.chat([Message(role=Role.USER, content="导航去虹桥机场，路上找个快充站")], [])
    assert cloud.calls == 0, "离线时不能打云端"
    assert llm.drain_decisions()[-1].reason == "offline"


async def test_cloud_failure_degrades_to_local_with_reason():
    cloud = FakeCloud(fail=True)
    llm = router(cloud=cloud)
    response = await llm.chat(
        [Message(role=Role.USER, content="导航去虹桥机场，路上找个快充站")], []
    )
    assert response.text or response.tool_calls, "降级后本地模型必须给出决策"
    decision = llm.drain_decisions()[-1]
    assert decision.route == "local"
    assert decision.reason.startswith("cloud_failed")
    assert cloud.calls == 1


async def test_cooldown_skips_cloud_for_subsequent_calls():
    now = {"t": 0.0}
    cloud = FakeCloud(fail=True)
    llm = RouterLLM(
        local=local_llm(), cloud=cloud, online=lambda: True, offline_cooldown_s=30.0,
        clock=lambda: now["t"],
    )
    message = [Message(role=Role.USER, content="导航去虹桥机场，路上找个快充站")]
    await llm.chat(message, [])
    now["t"] = 5.0
    await llm.chat(message, [])
    assert cloud.calls == 1, "冷却期内不再重复打云端"
    assert llm.drain_decisions()[-1].reason == "offline_cooldown"


async def test_no_cloud_configured_always_local():
    llm = RouterLLM(local=local_llm(), cloud=None, online=lambda: True)
    await llm.chat([Message(role=Role.USER, content="导航去虹桥机场，路上找个快充站")], [])
    assert llm.drain_decisions()[-1].reason == "no_cloud_configured"


def test_network_probe_caches_result(monkeypatch):
    now = {"t": 0.0}
    attempts = {"n": 0}

    def fake_connect(address, timeout=None):
        attempts["n"] += 1
        raise OSError("no network")

    monkeypatch.setattr("socket.create_connection", fake_connect)
    probe = NetworkProbe("https://api.example.com/v1", ttl_s=10.0, clock=lambda: now["t"])
    assert probe() is False
    assert probe() is False
    assert attempts["n"] == 1, "TTL 内用缓存"
    now["t"] = 11.0
    assert probe() is False
    assert attempts["n"] == 2


# ------------------------------------------------------------ 与 Runtime 集成
async def test_runtime_traces_routing_decision():
    llm = router()
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=MockGateway())
    session = Session.new()
    sink = MemorySink()
    result = await runtime.run(
        "现在车里多少度", session=session, stream=EventStream("r-1", [sink]), run_id="r-1"
    )
    assert result.state is RunState.COMPLETED
    routed = sink.find(EventType.LLM_ROUTED)
    assert routed and routed[0].payload["route"] == "local"
    assert routed[0].payload["reason"] == "simple_task"


async def test_runtime_can_use_cloud_for_complex_task():
    llm = router()
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=MockGateway())
    sink = MemorySink()
    result = await runtime.run(
        "导航去虹桥机场，路上找个快充站",
        session=Session.new(),
        stream=EventStream("r-1", [sink]),
        run_id="r-1",
    )
    assert result.state is RunState.COMPLETED
    assert sink.find(EventType.LLM_ROUTED)[0].payload["route"] == "cloud"


async def test_offline_degrade_end_to_end():
    """断网：复杂请求不能打云端，端侧规则仍能兜住核心车控，并诚实说明能力边界。"""
    llm = router(online=False)
    runtime = AgentRuntime(llm=llm, tools=build_registry(), gateway=MockGateway())
    session = Session.new()

    accepted = await runtime.run(
        "把空调调到24度", session=session, stream=EventStream("r-1", [MemorySink()]), run_id="r-1"
    )
    assert accepted.state is RunState.COMPLETED
    assert accepted.answer and "24" in accepted.answer

    complex_result = await runtime.run(
        "导航去虹桥机场，路上找个快充站",
        session=session,
        stream=EventStream("r-2", [MemorySink()]),
        run_id="r-2",
    )
    # 端侧规则仍能识别「机场」并执行导航，但不会假装做了云端规划
    assert complex_result.state is RunState.COMPLETED
    assert all(item["tool"] != "search_charging_station" for item in complex_result.tool_results)
