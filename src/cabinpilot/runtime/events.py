"""事件流 / Trace。

Runtime 是事件驱动的：每次模型调用、工具调用、状态迁移都产出一个 Event。
UI（SSE）和 jsonl trace 消费同一份事件，所以「演示看到的」和「事后回放的」
永远是同一条链路。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field


class EventType(StrEnum):
    RUN_STARTED = "run_started"
    STATE_CHANGED = "state_changed"
    CONTEXT_BUILT = "context_built"
    LLM_ROUTED = "llm_routed"
    MODEL_RESPONDED = "model_responded"
    TOOL_CALL_PLANNED = "tool_call_planned"
    TOOL_REJECTED = "tool_rejected"
    TOOL_RESULT = "tool_result"
    CONFIRM_REQUESTED = "confirm_requested"
    CONFIRM_RESOLVED = "confirm_resolved"
    RECOVERY_STARTED = "recovery_started"
    RECOVERY_REPLAY = "recovery_replay"
    CHECKPOINT_SAVED = "checkpoint_saved"
    ARTIFACT_WRITTEN = "artifact_written"
    ANSWER = "answer"
    BUDGET_EXCEEDED = "budget_exceeded"
    RUN_COMPLETED = "run_completed"
    RUN_FAILED = "run_failed"


class Event(BaseModel):
    run_id: str
    seq: int
    ts: datetime
    type: EventType
    payload: dict[str, Any] = Field(default_factory=dict)


class EventSink(Protocol):
    def write(self, event: Event) -> None: ...


class NullSink:
    def write(self, event: Event) -> None:  # noqa: D102
        pass


class MemorySink:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def write(self, event: Event) -> None:
        self.events.append(event)

    def types(self) -> list[EventType]:
        return [e.type for e in self.events]

    def find(self, event_type: EventType) -> list[Event]:
        return [e for e in self.events if e.type == event_type]


class JsonlSink:
    """一次 Run 一个文件，行序 = 事件序，可直接 tail / jq。"""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._fh = path.open("a", encoding="utf-8")

    def write(self, event: Event) -> None:
        self._fh.write(event.model_dump_json() + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


class ConsoleSink:
    """给 CLI 用的最小可读输出，够看就不要 TUI。"""

    _ICON = {
        EventType.RUN_STARTED: "▶",
        EventType.STATE_CHANGED: "·",
        EventType.CONTEXT_BUILT: "▤",
        EventType.LLM_ROUTED: "🧭",
        EventType.MODEL_RESPONDED: "🧠",
        EventType.TOOL_CALL_PLANNED: "→",
        EventType.TOOL_REJECTED: "✗",
        EventType.TOOL_RESULT: "←",
        EventType.CONFIRM_REQUESTED: "❓",
        EventType.CONFIRM_RESOLVED: "✅",
        EventType.RECOVERY_STARTED: "♻",
        EventType.RECOVERY_REPLAY: "↻",
        EventType.CHECKPOINT_SAVED: "💾",
        EventType.ARTIFACT_WRITTEN: "📦",
        EventType.ANSWER: "💬",
        EventType.BUDGET_EXCEEDED: "⏱",
        EventType.RUN_COMPLETED: "✔",
        EventType.RUN_FAILED: "✘",
    }

    def __init__(self, stream=sys.stderr, quiet: bool = False) -> None:
        self.stream = stream
        self.quiet = quiet

    def write(self, event: Event) -> None:
        if self.quiet:
            return
        icon = self._ICON.get(event.type, "*")
        self.stream.write(f"{icon} {event.type:<20} {_fmt(event.payload)}\n")

    def close(self) -> None:
        pass


def _fmt(payload: dict[str, Any], limit: int = 160) -> str:
    s = json.dumps(payload, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[: limit - 3] + "..."


class EventStream:
    """一个 Run 的事件发射器，负责 seq 单调递增 + 扇出到多个 sink。"""

    def __init__(
        self, run_id: str, sinks: list[EventSink] | None = None, *, start_seq: int = 0
    ) -> None:
        self.run_id = run_id
        self._sinks: list[EventSink] = list(sinks or [])
        self._seq = start_seq

    def ensure_min_seq(self, seq: int) -> None:
        """恢复一个 Run 时，seq 必须接在已落库的事件之后，否则会撞唯一索引被丢弃。"""
        self._seq = max(self._seq, seq)

    def add_sink(self, sink: EventSink) -> None:
        self._sinks.append(sink)

    def emit(self, type: EventType, **payload: Any) -> Event:
        self._seq += 1
        event = Event(
            run_id=self.run_id,
            seq=self._seq,
            ts=datetime.now(timezone.utc),
            type=type,
            payload=payload,
        )
        for sink in self._sinks:
            sink.write(event)
        return event
