"""端云路由：**规则优先，失败降级**。

车机上的路由不是「哪个模型强用哪个」，而是三条硬约束：

1. **离线可用**：断网时核心车控必须还能做 → 走本地；
2. **延迟**：简单指令（"我有点冷"）没必要上云，端侧几百毫秒就够；
3. **安全相关**：门锁/车窗这类词命中时留在本地（确定性、低延迟、可回放）。

云端失败（超时/5xx/断网）时：进入冷却期 → 本次降级到本地，并在 trace 里留
一条 `llm_routed` 事件。降级是**显式的**，不是静默换模型。
"""

from __future__ import annotations

import asyncio
import inspect
import socket
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from cabinpilot.llm.base import LLMClient, LLMError, Message, ModelResponse, Role

# 安全相关词：命中就走本地（低延迟 + 确定性）
RISK_WORDS = ("车门", "门锁", "锁车", "解锁", "上锁", "车窗", "开窗", "关窗", "打开车窗")
# 多步/跨域信号：命中就走云端（需要规划能力）
COMPLEX_HINTS = ("然后", "并且", "顺便", "路上", "沿途", "附近", "规划", "先", "再", "找")


@dataclass(frozen=True)
class RouteDecision:
    route: str  # local | cloud
    reason: str
    model: str
    utterance: str = ""

    def to_payload(self) -> dict[str, str]:
        return {
            "route": self.route,
            "reason": self.reason,
            "model": self.model,
            "utterance": self.utterance[:60],
        }


class NetworkProbe:
    """基于 TCP 连通性的在线探测（比 HTTP 便宜），结果带缓存。"""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 0.5,
        ttl_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        parsed = urlparse(base_url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.timeout_s = timeout_s
        self.ttl_s = ttl_s
        self.clock = clock
        self._cached: tuple[float, bool] | None = None

    def invalidate(self) -> None:
        self._cached = None

    def __call__(self) -> bool:
        now = self.clock()
        if self._cached is not None and now - self._cached[0] < self.ttl_s:
            return self._cached[1]
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout_s):
                reachable = True
        except OSError:
            reachable = False
        self._cached = (now, reachable)
        return reachable


class RouterLLM:
    def __init__(
        self,
        *,
        local: LLMClient,
        cloud: LLMClient | None,
        online: Callable[[], bool | Awaitable[bool]] | None = None,
        complex_min_chars: int = 16,
        offline_cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.local = local
        self.cloud = cloud
        self.online = online or (lambda: True)
        self.complex_min_chars = complex_min_chars
        self.offline_cooldown_s = offline_cooldown_s
        self.clock = clock
        self._offline_until = 0.0
        self._decisions: list[RouteDecision] = []

    # ---- LLMClient 协议 ----
    async def chat(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelResponse:
        utterance = _last_user_text(messages)
        decision = await self._decide(utterance)
        try:
            response = await (self.cloud if decision.route == "cloud" else self.local).chat(
                messages, tools
            )
        except LLMError as exc:
            if decision.route != "cloud" or self.local is None:
                raise
            # 云端失败：显式降级 + 进入冷却期，避免每次都白等一次超时
            self._offline_until = self.clock() + self.offline_cooldown_s
            degraded = RouteDecision(
                route="local",
                reason=f"cloud_failed:{type(exc).__name__}",
                model=getattr(self.local, "model", "local"),
                utterance=utterance,
            )
            self._decisions.append(degraded)
            return await self.local.chat(messages, tools)

        self._decisions.append(decision)
        return response

    async def _decide(self, utterance: str) -> RouteDecision:
        if self.cloud is None:
            return self._local("no_cloud_configured", utterance)
        if self.clock() < self._offline_until:
            return self._local("offline_cooldown", utterance)
        if not await _maybe_await(self.online()):
            self._offline_until = self.clock() + self.offline_cooldown_s
            return self._local("offline", utterance)
        if any(word in utterance for word in RISK_WORDS):
            return self._local("high_risk", utterance)
        if self._is_complex(utterance):
            return RouteDecision(
                route="cloud",
                reason="complex_task",
                model=getattr(self.cloud, "model", "cloud"),
                utterance=utterance,
            )
        return self._local("simple_task", utterance)

    def _local(self, reason: str, utterance: str) -> RouteDecision:
        return RouteDecision(
            route="local",
            reason=reason,
            model=getattr(self.local, "model", "local"),
            utterance=utterance,
        )

    def _is_complex(self, utterance: str) -> bool:
        if len(utterance) >= self.complex_min_chars:
            return True
        return any(hint in utterance for hint in COMPLEX_HINTS)

    # ---- 给 trace 用 ----
    def drain_decisions(self) -> list[RouteDecision]:
        decisions, self._decisions = self._decisions, []
        return decisions


def _last_user_text(messages: list[Message]) -> str:
    for message in reversed(messages):
        if message.role is Role.USER and message.content:
            return message.content
    return ""


async def _maybe_await(value: bool | Awaitable[bool]) -> bool:
    if inspect.isawaitable(value):
        return bool(await value)
    return bool(value)


def asyncio_probe(probe: NetworkProbe) -> Callable[[], Awaitable[bool]]:
    """把阻塞的 socket 探测丢到线程里，别卡住事件循环。"""

    async def check() -> bool:
        return await asyncio.to_thread(probe)

    return check
