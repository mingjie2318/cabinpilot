"""SQLite 持久化：Session / Run / Event / ToolCall(journal) / Checkpoint。

三条设计要点：

1. **执行顺序不变式**：`写 intent → 执行 → 写 result → checkpoint`。
   任何一步之后崩，重启都能判断「这个副作用到底发生过没有」。
2. **`tool_calls.idem_key` 是主键**：唯一索引就是幂等闸门，不靠应用层判断。
3. **events 从内存 sink 落库**：trace 不只是文件，能被 SQL 查询、能回放、能算指标。

单机 Demo 不上 Redis/Kafka：SQLite 有事务、WAL、零运维，`sqlite3` 直接可查。
"""

from __future__ import annotations

import json
import socket
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from cabinpilot.runtime.events import Event, EventSink
from cabinpilot.runtime.session import Session

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id      TEXT PRIMARY KEY,
    task_state_json TEXT NOT NULL,
    pending_json    TEXT,
    slots_json      TEXT NOT NULL,
    history_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id              TEXT PRIMARY KEY,
    session_id          TEXT NOT NULL,
    utterance           TEXT NOT NULL,
    status              TEXT NOT NULL,
    state               TEXT,
    answer              TEXT,
    error               TEXT,
    prompt_version      TEXT,
    tool_schema_version TEXT,
    lease_owner         TEXT,
    lease_expires_at    REAL,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);

CREATE TABLE IF NOT EXISTS events (
    event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    ts           TEXT NOT NULL,
    type         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE (run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);

CREATE TABLE IF NOT EXISTS tool_calls (
    idem_key    TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    call_id     TEXT NOT NULL,
    tool        TEXT NOT NULL,
    args_json   TEXT NOT NULL,
    risk        TEXT,
    idempotent  INTEGER NOT NULL DEFAULT 1,
    status      TEXT NOT NULL,
    result_json TEXT,
    started_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tool_calls_run ON tool_calls(run_id);

CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL,
    state_json    TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checkpoints_run ON checkpoints(run_id);
"""

RUN_STATUS = ("RUNNING", "WAITING_CONFIRMATION", "COMPLETED", "FAILED", "CANCELLED")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


class StoreEventSink(EventSink):
    """把事件流直接落库：trace 可 SQL 查询，不依赖 jsonl 文件。"""

    def __init__(self, store: Store) -> None:
        self.store = store

    def write(self, event: Event) -> None:
        self.store.append_event(event)


class Store:
    def __init__(self, path: Path | str, *, owner: str | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.owner = owner or f"{socket.gethostname()}:{id(self):x}"
        self._conn = sqlite3.connect(self.path, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ---------------------------------------------------------- sessions
    def save_session(self, session: Session) -> None:
        now = _now()
        self._conn.execute(
            """
            INSERT INTO sessions (session_id, task_state_json, pending_json, slots_json,
                                  history_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                task_state_json = excluded.task_state_json,
                pending_json    = excluded.pending_json,
                slots_json      = excluded.slots_json,
                history_json    = excluded.history_json,
                updated_at      = excluded.updated_at
            """,
            (
                session.session_id,
                _dumps(session.task_state.to_dict()),
                _dumps(session.pending.to_payload(include_remaining=True)) if session.pending else None,
                _dumps(session.slots),
                _dumps([m.model_dump(mode="json") for m in session.history]),
                now,
                now,
            ),
        )
        self._conn.commit()

    def load_session(self, session_id: str) -> Session:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"session 不存在: {session_id}")
        return Session.from_dict(
            {
                "session_id": row["session_id"],
                "task_state": json.loads(row["task_state_json"]),
                "pending": json.loads(row["pending_json"]) if row["pending_json"] else None,
                "slots": json.loads(row["slots_json"]),
                "history": json.loads(row["history_json"]),
            }
        )

    # -------------------------------------------------------------- runs
    def start_run(
        self,
        run_id: str,
        session_id: str,
        utterance: str,
        *,
        prompt_version: str,
        tool_schema_version: str,
        lease_ttl_s: float = 120.0,
    ) -> None:
        now = _now()
        self._conn.execute(
            """
            INSERT INTO runs (run_id, session_id, utterance, status, prompt_version,
                              tool_schema_version, lease_owner, lease_expires_at,
                              created_at, updated_at)
            VALUES (?, ?, ?, 'RUNNING', ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                session_id,
                utterance,
                prompt_version,
                tool_schema_version,
                self.owner,
                time.time() + lease_ttl_s,
                now,
                now,
            ),
        )
        self._conn.commit()

    def heartbeat(self, run_id: str, lease_ttl_s: float = 120.0) -> None:
        self._conn.execute(
            "UPDATE runs SET lease_expires_at = ?, updated_at = ? WHERE run_id = ?",
            (time.time() + lease_ttl_s, _now(), run_id),
        )
        self._conn.commit()

    def finish_run(
        self,
        run_id: str,
        status: str,
        *,
        state: str | None = None,
        answer: str | None = None,
        error: str | None = None,
    ) -> None:
        if status not in RUN_STATUS:
            raise ValueError(f"未知 run status: {status}")
        self._conn.execute(
            """
            UPDATE runs SET status = ?, state = ?, answer = ?, error = ?,
                            lease_owner = NULL, lease_expires_at = NULL, updated_at = ?
            WHERE run_id = ?
            """,
            (status, state, answer, error, _now(), run_id),
        )
        self._conn.commit()

    def update_run_state(self, run_id: str, state: str) -> None:
        self._conn.execute(
            "UPDATE runs SET state = ?, updated_at = ? WHERE run_id = ?",
            (state, _now(), run_id),
        )
        self._conn.commit()

    def claim_run(self, run_id: str, lease_ttl_s: float = 120.0, *, force: bool = False) -> bool:
        """抢占租约。

        默认：别的进程租约还没过期就拒绝接管（防止两个进程同时恢复同一个 Run）。
        force：人工确认「上一个进程已死」后强制接管（演示/运维用）。
        """
        now = time.time()
        if force:
            cur = self._conn.execute(
                """
                UPDATE runs SET lease_owner = ?, lease_expires_at = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (self.owner, now + lease_ttl_s, _now(), run_id),
            )
        else:
            cur = self._conn.execute(
                """
                UPDATE runs SET lease_owner = ?, lease_expires_at = ?, updated_at = ?
                WHERE run_id = ? AND (lease_expires_at IS NULL OR lease_expires_at < ?)
                """,
                (self.owner, now + lease_ttl_s, _now(), run_id, now),
            )
        self._conn.commit()
        return cur.rowcount > 0

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list_runs(self, limit: int = 20, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def orphan_runs(self, now: float | None = None) -> list[dict[str, Any]]:
        """状态还是 RUNNING 但租约已过期 —— 上次很可能是 kill -9 / 断电。"""
        now = time.time() if now is None else now
        rows = self._conn.execute(
            """
            SELECT * FROM runs
            WHERE status = 'RUNNING' AND (lease_expires_at IS NULL OR lease_expires_at < ?)
            ORDER BY created_at DESC
            """,
            (now,),
        ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------ events
    def append_event(self, event: Event) -> None:
        self._conn.execute(
            """
            INSERT OR IGNORE INTO events (run_id, seq, ts, type, payload_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                event.run_id,
                event.seq,
                event.ts.isoformat(),
                str(event.type),
                _dumps(event.payload),
            ),
        )
        self._conn.commit()

    def max_event_seq(self, run_id: str) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM events WHERE run_id = ?", (run_id,)
        ).fetchone()
        return int(row[0] if row else 0)

    def events_for(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
        ).fetchall()
        return [
            {**dict(row), "payload": json.loads(row["payload_json"])} for row in rows
        ]

    # --------------------------------------------------- tool calls (journal)
    def begin_tool_call(
        self,
        *,
        idem_key: str,
        run_id: str,
        call_id: str,
        tool: str,
        args: dict[str, Any],
        risk: str,
        idempotent: bool,
    ) -> bool:
        """返回 True 表示这是新调用；False 表示已存在（重复/恢复）。"""
        cur = self._conn.execute(
            """
            INSERT OR IGNORE INTO tool_calls
                (idem_key, run_id, call_id, tool, args_json, risk, idempotent,
                 status, started_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'STARTED', ?)
            """,
            (idem_key, run_id, call_id, tool, _dumps(args), risk, int(idempotent), _now()),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def finish_tool_call(self, idem_key: str, status: str, result: dict[str, Any]) -> None:
        if status not in ("OK", "FAILED"):
            raise ValueError(f"未知 tool_call status: {status}")
        self._conn.execute(
            "UPDATE tool_calls SET status = ?, result_json = ?, finished_at = ? WHERE idem_key = ?",
            (status, _dumps(result), _now(), idem_key),
        )
        self._conn.commit()

    def get_tool_call(self, idem_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM tool_calls WHERE idem_key = ?", (idem_key,)
        ).fetchone()
        if row is None:
            return None
        payload = dict(row)
        payload["args"] = json.loads(row["args_json"])
        payload["result"] = json.loads(row["result_json"]) if row["result_json"] else None
        return payload

    def in_flight_calls(self, run_id: str) -> list[dict[str, Any]]:
        """intent 已写、result 未写：崩溃发生在「执行中」。"""
        rows = self._conn.execute(
            "SELECT * FROM tool_calls WHERE run_id = ? AND status = 'STARTED' ORDER BY started_at",
            (run_id,),
        ).fetchall()
        return [
            {**dict(row), "args": json.loads(row["args_json"])} for row in rows
        ]

    def tool_calls_for(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM tool_calls WHERE run_id = ? ORDER BY started_at", (run_id,)
        ).fetchall()
        return [
            {**dict(row), "args": json.loads(row["args_json"])} for row in rows
        ]

    # -------------------------------------------------------- checkpoints
    def save_checkpoint(self, run_id: str, payload: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO checkpoints (run_id, state_json, created_at) VALUES (?, ?, ?)",
            (run_id, _dumps(payload), _now()),
        )
        self._conn.commit()

    def latest_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM checkpoints WHERE run_id = ? ORDER BY checkpoint_id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return json.loads(row["state_json"]) if row else None

    def checkpoints_for(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM checkpoints WHERE run_id = ? ORDER BY checkpoint_id", (run_id,)
        ).fetchall()
        return [json.loads(row["state_json"]) for row in rows]

    # ------------------------------------------------------------ helpers
    def counts(self) -> dict[str, int]:
        tables: Iterable[str] = ("sessions", "runs", "events", "tool_calls", "checkpoints")
        return {
            table: self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        }
