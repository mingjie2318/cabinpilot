"""进程内事件总线：把 Runtime 的 EventStream 扇出给所有 SSE 订阅者。

Runtime 不知道 HTTP / SSE 的存在：它只是往 EventStream 加一个 sink。
HMI、trace.jsonl、SQLite、测试 MemorySink 全部是并列的 sink —— 这就是为什么
「演示看到的」和「事后回放的」一定是同一条链路。
"""

from __future__ import annotations

import asyncio
from typing import Iterable

from cabinpilot.runtime.events import Event, EventSink


class EventBus:
    def __init__(self, max_queue: int = 500) -> None:
        self._subscribers: set[asyncio.Queue[Event]] = set()
        self._max_queue = max_queue

    def subscribe(self) -> asyncio.Queue[Event]:
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=self._max_queue)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[Event]) -> None:
        self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def publish(self, event: Event) -> None:
        """慢客户端直接丢事件，绝不阻塞 Runtime。"""
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                continue

    def sink(self) -> EventSink:
        return _BusSink(self)


class _BusSink:
    def __init__(self, bus: EventBus) -> None:
        self.bus = bus

    def write(self, event: Event) -> None:
        self.bus.publish(event)


def format_sse(event: Event) -> str:
    """SSE 帧：event 名 = 事件类型，data = 完整 JSON（含 run_id/seq/payload）。"""
    return f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"


class ApiState:
    """HMI 需要的最小共享状态（会话表 + 事件总线 + 每会话串行锁）。"""

    def __init__(self) -> None:
        self.sessions: dict[str, object] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.bus = EventBus()

    def lock_for(self, session_id: str) -> asyncio.Lock:
        return self.locks.setdefault(session_id, asyncio.Lock())
