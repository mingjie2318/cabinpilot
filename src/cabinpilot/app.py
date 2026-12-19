"""依赖装配。

显式工厂，不用 DI 框架：一个模块就能看清「谁依赖谁」，面试也讲得清。
"""

from __future__ import annotations

from dataclasses import dataclass

from cabinpilot.config import Config
from cabinpilot.gateway.base import Gateway
from cabinpilot.gateway.client import UnixSocketGateway
from cabinpilot.gateway.mock import MockGateway
from cabinpilot.llm.base import LLMClient
from cabinpilot.llm.mock import RuleLLM
from cabinpilot.llm.openai_client import OpenAICompatLLM
from cabinpilot.llm.router import NetworkProbe, RouterLLM, asyncio_probe
from cabinpilot.runtime.budget import Budget
from cabinpilot.runtime.context import ContextBuilder
from cabinpilot.runtime.loop import AgentRuntime
from cabinpilot.runtime.store import Store
from cabinpilot.tools.policy import Policy
from cabinpilot.tools.registry import ToolRegistry
from cabinpilot.tools.schemas import RiskLevel
from cabinpilot.tools.vehicle import build_registry


@dataclass
class App:
    config: Config
    llm: LLMClient
    gateway: Gateway
    tools: ToolRegistry
    runtime: AgentRuntime
    store: Store | None = None

    def close(self) -> None:
        if self.store is not None:
            self.store.close()


def build_cloud_llm(config: Config) -> OpenAICompatLLM | None:
    if not config.llm.base_url:
        return None
    return OpenAICompatLLM(
        base_url=str(config.llm.base_url),
        model=config.llm.model,
        api_key_env=config.llm.api_key_env,
        timeout_s=config.llm.timeout_s,
        temperature=config.llm.temperature,
        max_tokens=config.llm.max_tokens,
    )


def build_local_llm(config: Config) -> LLMClient:
    """端侧：mock 规则兜底，或真正的 llama.cpp server（OpenAI-compatible）。"""
    if config.local.provider == "mock" or not config.local.enabled:
        return RuleLLM.from_yaml(config.local.script)
    return OpenAICompatLLM(
        base_url=config.local.base_url,
        model=config.local.model,
        api_key_env=config.local.api_key_env,
        timeout_s=config.local.timeout_s,
        temperature=config.llm.temperature,
        max_tokens=config.llm.max_tokens,
    )


def build_llm(config: Config) -> LLMClient:
    provider = config.llm.provider
    if provider == "mock":
        return RuleLLM.from_yaml(config.mock.script)
    if provider == "openai":
        cloud = build_cloud_llm(config)
        if cloud is None:
            raise ValueError("llm.provider=openai 需要 llm.base_url")
        return cloud
    if provider == "router":
        cloud = build_cloud_llm(config)
        local = build_local_llm(config)
        probe = NetworkProbe(str(config.llm.base_url), ttl_s=config.router.probe_ttl_s)
        return RouterLLM(
            local=local,
            cloud=cloud,
            online=asyncio_probe(probe) if cloud else None,
            complex_min_chars=config.router.complex_min_chars,
            offline_cooldown_s=config.router.offline_cooldown_s,
        )
    raise ValueError(f"暂不支持的 llm.provider: {provider}")


def build_gateway(config: Config) -> Gateway:
    if config.gateway.backend == "mock":
        return MockGateway()
    if config.gateway.backend == "unix":
        return UnixSocketGateway(config.gateway.socket, timeout_s=config.gateway.timeout_s)
    raise ValueError(f"暂不支持的 gateway.backend: {config.gateway.backend}")


def create_app(
    config: Config | None = None,
    *,
    gateway: Gateway | None = None,
    store: Store | None = None,
) -> App:
    config = config or Config.load()
    llm = build_llm(config)
    gw = gateway or build_gateway(config)
    tools = build_registry(gw)
    if store is None and config.storage.enabled:
        store = Store(config.storage.path)
    context = ContextBuilder(
        max_tokens=config.runtime.context_window_tokens,
        recent_messages=config.runtime.recent_messages,
        compress_at=config.runtime.context_compress_at,
    )
    runtime = AgentRuntime(
        llm=llm,
        tools=tools,
        gateway=gw,
        budget=Budget(
            max_steps=config.runtime.max_steps,
            max_tokens=config.runtime.max_tokens,
            wall_clock_s=config.runtime.wall_clock_s,
            tool_timeout_s=config.runtime.tool_timeout_s,
        ),
        context=context,
        artifacts_dir=config.runtime.artifacts_dir,
        tool_result_max_chars=config.runtime.tool_result_max_chars,
        policy=Policy(confirm_risk=RiskLevel(config.runtime.confirm_risk)),
        store=store,
        lease_ttl_s=config.storage.lease_ttl_s,
    )
    return App(config=config, llm=llm, gateway=gw, tools=tools, runtime=runtime, store=store)
