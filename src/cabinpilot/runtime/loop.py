"""Agent Loop。

一轮 Run 的结构（最终形态）：

    预算 → 上下文打包 → 模型 → 逐个校验 → 策略门控 → 执行 → 回到模型
                                     ↓
                              need_confirm → WAITING_CONFIRMATION（挂起，可跨轮恢复）

安全约定：模型只产出调用意图；**能不能执行由 Policy 决定**，确认后要**重跑 Policy**
（车况可能已经变了），但用户刚确认过的同一调用不重复问第二遍。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cabinpilot.gateway.base import Gateway, GatewayError
from cabinpilot.llm.base import LLMClient, Message, ModelResponse, Role, ToolCall
from cabinpilot.runtime.artifacts import ArtifactStore
from cabinpilot.runtime.budget import Budget, BudgetExceeded, BudgetTracker
from cabinpilot.runtime.context import ContextBuilder, ContextPack, TaskState
from cabinpilot.runtime.events import EventStream, EventType, NullSink
from cabinpilot.runtime.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from cabinpilot.runtime.session import (
    PendingConfirmation,
    Session,
    classify_confirmation,
)
from cabinpilot.runtime.state import RunState, StateMachine
from cabinpilot.tools.policy import Policy
from cabinpilot.tools.registry import ToolError, ToolNotFound, ToolRegistry


@dataclass
class RunResult:
    run_id: str
    state: RunState
    answer: str | None = None
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    steps: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    session_id: str | None = None
    pending: dict[str, Any] | None = None

    @property
    def needs_confirmation(self) -> bool:
        return self.state is RunState.WAITING_CONFIRMATION


class AgentRuntime:
    def __init__(
        self,
        llm: LLMClient,
        tools: ToolRegistry,
        gateway: Gateway,
        budget: Budget | None = None,
        *,
        system_prompt: str = SYSTEM_PROMPT,
        context: ContextBuilder | None = None,
        artifacts_dir: Path | None = None,
        tool_result_max_chars: int = 2000,
        policy: Policy | None = None,
    ) -> None:
        self.llm = llm
        self.tools = tools
        self.gateway = gateway
        self.budget = budget or Budget()
        self.system_prompt = system_prompt
        self.context = context or ContextBuilder()
        self.artifacts_dir = artifacts_dir
        self.tool_result_max_chars = tool_result_max_chars
        self.policy = policy or Policy()
        self.schema_version = _schema_version(tools)

    # ------------------------------------------------------------------ run
    async def run(
        self,
        utterance: str,
        *,
        session: Session | None = None,
        stream: EventStream | None = None,
        run_id: str | None = None,
    ) -> RunResult:
        session = session or Session.new()
        run_id = run_id or f"r-{uuid.uuid4().hex[:8]}"
        events = stream or EventStream(run_id, [NullSink()])
        sm = StateMachine()
        tracker = BudgetTracker(self.budget)
        result = RunResult(run_id=run_id, state=RunState.IDLE, session_id=session.session_id)
        artifacts = ArtifactStore(self.artifacts_dir, run_id) if self.artifacts_dir else None

        events.emit(
            EventType.RUN_STARTED,
            utterance=utterance,
            session_id=session.session_id,
            prompt_version=PROMPT_VERSION,
            tool_schema_version=self.schema_version,
        )

        try:
            self._goto(sm, events, RunState.LISTENING)

            if session.has_pending:
                verdict = classify_confirmation(utterance)
                if verdict is not None:
                    return await self._resolve_confirmation(
                        utterance, verdict, sm, events, session, tracker, result, artifacts
                    )
                # 用户改口：原待确认操作直接丢弃，**不执行**（安全默认）
                pending = session.pending
                assert pending is not None
                events.emit(
                    EventType.CONFIRM_RESOLVED,
                    approved=False,
                    note="用户改口，原待确认操作已丢弃",
                    **pending.to_payload(),
                )
                session.clear_pending()

            session.record_utterance(utterance)
            if not session.task_state.goal:
                session.task_state.goal = utterance

            self._goto(sm, events, RunState.THINKING)
            return await self._loop(sm, events, session, tracker, result, artifacts, seen=set())

        except BudgetExceeded as exc:
            events.emit(
                EventType.BUDGET_EXCEEDED, kind=str(exc.kind), used=exc.used, limit=exc.limit
            )
            result.error = str(exc)
            result.state = self._fail(sm, events, reason=str(exc), code="BUDGET_EXCEEDED")
            return self._finish(result, tracker)
        except Exception as exc:  # noqa: BLE001 —— Runtime 必须兜底，不能让进程崩
            result.error = f"{type(exc).__name__}: {exc}"
            result.state = self._fail(sm, events, reason=result.error, code="INTERNAL_ERROR")
            return self._finish(result, tracker)

    # --------------------------------------------------------------- loop
    async def _loop(
        self,
        sm: StateMachine,
        events: EventStream,
        session: Session,
        tracker: BudgetTracker,
        result: RunResult,
        artifacts: ArtifactStore | None,
        *,
        seen: set[str],
    ) -> RunResult:
        while True:
            tracker.start_step()
            pack = self.context.build(
                system_prompt=self.system_prompt,
                history=session.history,
                task_state=session.task_state,
            )
            events.emit(EventType.CONTEXT_BUILT, **pack.trace_payload())

            response = await self._ask(pack)
            prompt_tokens = max(response.usage.prompt_tokens, pack.tokens)
            tracker.record_usage(prompt_tokens, response.usage.completion_tokens)
            events.emit(
                EventType.MODEL_RESPONDED,
                model=response.model,
                latency_ms=round(response.usage.latency_ms, 1),
                prompt_tokens=prompt_tokens,
                completion_tokens=response.usage.completion_tokens,
                context_tokens=pack.tokens,
                tool_calls=[c.name for c in response.tool_calls],
                text=response.text,
            )

            if not response.tool_calls:
                return self._respond(sm, events, session, tracker, result, response.text or "")

            session.history.append(
                Message(
                    role=Role.ASSISTANT,
                    content=response.text,
                    tool_calls=response.tool_calls,
                )
            )
            suspended = await self._execute_calls(
                response.tool_calls,
                sm=sm,
                events=events,
                session=session,
                result=result,
                artifacts=artifacts,
                seen=seen,
            )
            if suspended:
                result.state = sm.state
                result.pending = session.pending.to_payload() if session.pending else None
                return self._finish(result, tracker)
            self._goto(sm, events, RunState.THINKING)

    # ------------------------------------------------------------ confirm
    async def _resolve_confirmation(
        self,
        utterance: str,
        verdict: str,
        sm: StateMachine,
        events: EventStream,
        session: Session,
        tracker: BudgetTracker,
        result: RunResult,
        artifacts: ArtifactStore | None,
    ) -> RunResult:
        pending = session.pending
        assert pending is not None
        session.record_utterance(utterance)
        approved = verdict == "confirm"
        events.emit(
            EventType.CONFIRM_RESOLVED,
            approved=approved,
            waited_s=pending.waited_s(),
            **pending.to_payload(),
        )
        session.clear_pending()
        self._goto(sm, events, RunState.THINKING)

        if not approved:
            return self._respond(sm, events, session, tracker, result, "已取消，没有执行。")

        # 用户确认后重跑 policy：车况可能已经变了（P 挡 → 30 km/h）。
        # 同一调用刚被用户确认，不再问第二遍；但硬性拒绝仍然生效。
        calls = [ToolCall(id=pending.call_id, name=pending.tool, args=pending.args)]
        calls += [ToolCall(id=c["id"], name=c["name"], args=c["args"]) for c in pending.remaining]
        suspended = await self._execute_calls(
            calls,
            sm=sm,
            events=events,
            session=session,
            result=result,
            artifacts=artifacts,
            seen=set(),
            already_confirmed=True,
        )
        if suspended:
            result.state = sm.state
            result.pending = session.pending.to_payload() if session.pending else None
            return self._finish(result, tracker)

        self._goto(sm, events, RunState.THINKING)
        return await self._loop(sm, events, session, tracker, result, artifacts, seen=set())

    # ------------------------------------------------------- tool pipeline
    async def _execute_calls(
        self,
        calls: list[ToolCall],
        *,
        sm: StateMachine,
        events: EventStream,
        session: Session,
        result: RunResult,
        artifacts: ArtifactStore | None,
        seen: set[str],
        already_confirmed: bool = False,
    ) -> bool:
        """逐个处理调用。返回 True 表示挂起等确认（Run 结束在 WAITING_CONFIRMATION）。"""
        if sm.state is not RunState.WAITING_TOOL:
            self._goto(sm, events, RunState.WAITING_TOOL)

        for index, call in enumerate(calls):
            events.emit(
                EventType.TOOL_CALL_PLANNED, call_id=call.id, tool=call.name, args=call.args
            )
            try:
                spec = self.tools.get(call.name)
                args = self.tools.validate(call.name, call.args)
            except ToolError as exc:
                code = "UNKNOWN_TOOL" if isinstance(exc, ToolNotFound) else "INVALID_ARGS"
                self._reject(events, session, result, call, str(exc), code)
                continue

            signature = _signature(call)
            if signature in seen:
                self._reject(
                    events,
                    session,
                    result,
                    call,
                    "该工具调用已执行过，拒绝重复执行",
                    "DUPLICATE_CALL",
                )
                continue

            decision = self.policy.check(spec, args, await self.gateway.snapshot())
            if decision.rejected:
                self._reject(
                    events, session, result, call, decision.reason, "POLICY_DENIED", decision.rule
                )
                continue

            if decision.need_confirm and not already_confirmed:
                session.begin_pending(
                    PendingConfirmation(
                        call_id=call.id,
                        tool=call.name,
                        args=call.args,
                        reason=decision.reason,
                        risk=spec.risk.value,
                        rule=decision.rule,
                        remaining=[c.model_dump() for c in calls[index + 1 :]],
                    )
                )
                self._goto(sm, events, RunState.WAITING_CONFIRMATION)
                events.emit(EventType.CONFIRM_REQUESTED, **session.pending.to_payload())  # type: ignore[union-attr]
                return True

            seen.add(signature)
            if sm.state is not RunState.EXECUTING:
                self._goto(sm, events, RunState.EXECUTING)
            outcome = await self._execute(call, spec, args, events)
            result.tool_results.append(outcome)

            if outcome["ok"]:
                session.task_state.record_action(_action_summary(call))
                session.record_slot(call.name, call.args)
            else:
                session.task_state.record_failure(
                    f"{call.name}: {outcome.get('reason') or outcome.get('code')}"
                )
            session.history.append(self._tool_message(call, outcome, artifacts, events))
        return False

    # ------------------------------------------------------------ helpers
    async def _ask(self, pack: ContextPack) -> ModelResponse:
        return await self.llm.chat(pack.messages, self.tools.schemas())

    def _respond(
        self,
        sm: StateMachine,
        events: EventStream,
        session: Session,
        tracker: BudgetTracker,
        result: RunResult,
        answer: str,
    ) -> RunResult:
        result.answer = answer
        session.record_assistant(answer)
        self._goto(sm, events, RunState.RESPONDING)
        events.emit(EventType.ANSWER, text=answer)
        self._goto(sm, events, RunState.COMPLETED)
        events.emit(
            EventType.RUN_COMPLETED,
            answer=answer,
            tool_calls=len(result.tool_results),
            **tracker.snapshot(),
        )
        result.state = sm.state
        return self._finish(result, tracker)

    def _tool_message(
        self,
        call: ToolCall,
        outcome: dict[str, Any],
        artifacts: ArtifactStore | None,
        events: EventStream,
    ) -> Message:
        """大结果外置：上下文只留结论 + artifact 引用，原始 JSON 落盘可追。"""
        content = _json(outcome)
        if artifacts is not None and len(content) > self.tool_result_max_chars:
            artifact = artifacts.put("tool_result", outcome)
            events.emit(
                EventType.ARTIFACT_WRITTEN,
                artifact_id=artifact.artifact_id,
                kind=artifact.kind,
                size=artifact.size,
                path=str(artifact.path),
            )
            content = _json(
                {
                    **artifact.ref(),
                    "tool": call.name,
                    "ok": outcome.get("ok", True),
                    "note": "结果较大，已外置；摘要见前文，需要细节请重新调用工具。",
                    "preview": content[:200],
                }
            )
        return Message(role=Role.TOOL, content=content, tool_call_id=call.id)

    @staticmethod
    def _reject(
        events: EventStream,
        session: Session,
        result: RunResult,
        call: ToolCall,
        reason: str,
        code: str,
        rule: str | None = None,
    ) -> None:
        """拒绝 = 不执行 + 把原因回灌给模型（让它换方案或解释），并留痕。"""
        events.emit(
            EventType.TOOL_REJECTED,
            call_id=call.id,
            tool=call.name,
            reason=reason,
            code=code,
            rule=rule,
        )
        session.history.append(
            Message(role=Role.TOOL, content=_err_json(code, reason), tool_call_id=call.id)
        )
        result.tool_results.append(
            {"tool": call.name, "ok": False, "code": code, "reason": reason, "rule": rule}
        )
        session.task_state.record_failure(f"{call.name}: {code}")

    async def _execute(
        self, call: ToolCall, spec: Any, args: Any, events: EventStream
    ) -> dict[str, Any]:
        try:
            data = await asyncio.wait_for(spec.handler(args, self.gateway), timeout=spec.timeout_s)
        except asyncio.TimeoutError:
            outcome = {
                "tool": call.name,
                "ok": False,
                "code": "TIMEOUT",
                "reason": f"工具超时（>{spec.timeout_s}s）",
            }
        except GatewayError as exc:
            outcome = {"tool": call.name, "ok": False, "code": str(exc.code), "reason": exc.message}
        else:
            outcome = {"tool": call.name, "ok": True, "data": data}
        events.emit(EventType.TOOL_RESULT, call_id=call.id, **outcome)
        return outcome

    @staticmethod
    def _goto(sm: StateMachine, events: EventStream, state: RunState) -> None:
        if sm.state is state:
            return
        transition = sm.apply(state)
        events.emit(
            EventType.STATE_CHANGED,
            **{"from": str(transition.from_state), "to": str(transition.to_state)},
        )

    @staticmethod
    def _finish(result: RunResult, tracker: BudgetTracker) -> RunResult:
        result.steps = tracker.steps
        result.usage = tracker.snapshot()
        return result

    @staticmethod
    def _fail(sm: StateMachine, events: EventStream, *, reason: str, code: str) -> RunState:
        if not sm.state.is_terminal:
            transition = sm.apply(RunState.FAILED)
            events.emit(
                EventType.STATE_CHANGED,
                **{"from": str(transition.from_state), "to": str(transition.to_state)},
            )
        events.emit(EventType.RUN_FAILED, reason=reason, code=code)
        return sm.state


def _signature(call: ToolCall) -> str:
    return f"{call.name}:{json.dumps(call.args, sort_keys=True, ensure_ascii=False)}"


def _schema_version(tools: ToolRegistry) -> str:
    """工具 Schema 版本：改了 schema 就该能在 trace 里看出来。"""
    raw = json.dumps(tools.schemas(), sort_keys=True, ensure_ascii=False)
    return "ts-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


def _action_summary(call: ToolCall) -> str:
    args = json.dumps(call.args, ensure_ascii=False, sort_keys=True)
    return f"{call.name} {args}"


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _err_json(code: str, reason: str) -> str:
    return _json({"ok": False, "code": code, "reason": reason})
