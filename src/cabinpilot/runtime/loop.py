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
import os
import signal
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cabinpilot.gateway.base import Gateway, GatewayError
from cabinpilot.llm.base import LLMClient, Message, ModelResponse, Role, ToolCall
from cabinpilot.runtime.artifacts import ArtifactStore
from cabinpilot.runtime.budget import Budget, BudgetExceeded, BudgetTracker
from cabinpilot.runtime.checkpoint import RunCheckpoint, idem_key
from cabinpilot.runtime.context import ContextBuilder, ContextPack, TaskState
from cabinpilot.runtime.events import EventStream, EventType, NullSink
from cabinpilot.runtime.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from cabinpilot.runtime.session import (
    PendingConfirmation,
    Session,
    classify_confirmation,
)
from cabinpilot.runtime.state import RunState, StateMachine
from cabinpilot.runtime.store import Store, StoreEventSink
from cabinpilot.tools.policy import Policy
from cabinpilot.tools.registry import ToolError, ToolNotFound, ToolRegistry


class SimulatedCrash(RuntimeError):
    """测试/评测用：用异常模拟「进程在这里被 kill -9」，不真的杀进程。

    语义与 SIGKILL 一致：此处之后的代码（含任何内存清理/落库）都不会执行。
    """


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
    recovered: bool = False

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
        store: Store | None = None,
        lease_ttl_s: float = 120.0,
        crash_plan: tuple[str, int] | None = None,
        crash_raises: bool = False,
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
        self.store = store
        self.lease_ttl_s = lease_ttl_s
        # 演示/测试用：在指定时机 kill -9 自己，验证恢复路径（mode, 第 N 个工具之后）
        self.crash_plan = crash_plan
        self.crash_raises = crash_raises
        self._tools_executed = 0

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

        self._tools_executed = 0
        if self.store is not None:
            events.add_sink(StoreEventSink(self.store))
            self.store.start_run(
                run_id,
                session.session_id,
                utterance,
                prompt_version=PROMPT_VERSION,
                tool_schema_version=self.schema_version,
                lease_ttl_s=self.lease_ttl_s,
            )
            self.store.save_session(session)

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
                    pending = session.pending
                    assert pending is not None
                    resolved = await self._resolve_confirmation(
                        utterance, verdict, sm, events, session, tracker, result, artifacts
                    )
                    self._close_superseded_run(pending, approved=verdict == "confirm")
                    return resolved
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
                self._close_superseded_run(pending, approved=False, reason="用户改口")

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
            if self.store is not None:
                self.store.save_session(session)
                self.store.finish_run(
                    run_id, "FAILED", state=str(result.state), error=result.error
                )
            return self._finish(result, tracker)
        except SimulatedCrash:
            # 模拟硬崩溃：必须穿透兜底，否则「兜底」会把崩溃也变成一条 FAILED 记录
            raise
        except Exception as exc:  # noqa: BLE001 —— Runtime 必须兜底，不能让进程崩
            result.error = f"{type(exc).__name__}: {exc}"
            result.state = self._fail(sm, events, reason=result.error, code="INTERNAL_ERROR")
            if self.store is not None:
                self.store.save_session(session)
                self.store.finish_run(
                    run_id, "FAILED", state=str(result.state), error=result.error
                )
            return self._finish(result, tracker)

    # --------------------------------------------------------------- resume
    async def resume(
        self, run_id: str, *, stream: EventStream | None = None, force: bool = False
    ) -> RunResult:
        """从最后一个 checkpoint 继续一个被 kill / 断电打断的 Run。

        恢复顺序（每一步都基于已提交事务，不依赖内存）：
          1. 读 Run + Session（含待确认项）+ 最近 checkpoint；
          2. 等确认的 Run 继续等，**绝不自动执行**；
          3. 抢租约（别的进程还活着就拒绝接管）；
          4. 处理「intent 已写、result 未写」的在途调用（幂等工具重放，非幂等标 UNKNOWN）；
          5. 回到模型循环，把剩下的事做完。
        """
        if self.store is None:
            raise RuntimeError("未配置 store，无法恢复")
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"run 不存在: {run_id}")

        session = self.store.load_session(run["session_id"])
        events = stream or EventStream(run_id, [NullSink()])
        events.add_sink(StoreEventSink(self.store))
        events.ensure_min_seq(self.store.max_event_seq(run_id))

        if run["status"] in ("COMPLETED", "CANCELLED"):
            # 已结束的 Run 不能再被恢复：重复恢复 = 重复副作用
            raise RuntimeError(f"Run 已结束（{run['status']}），拒绝重复恢复: {run_id}")

        if run["status"] == "WAITING_CONFIRMATION" or session.has_pending:
            events.emit(
                EventType.RECOVERY_STARTED,
                previous_state=run.get("state"),
                action="wait_for_confirmation",
            )
            return RunResult(
                run_id=run_id,
                state=RunState.WAITING_CONFIRMATION,
                session_id=session.session_id,
                pending=session.pending.to_payload() if session.pending else None,
                recovered=True,
            )

        if not self.store.claim_run(run_id, self.lease_ttl_s, force=force):
            raise RuntimeError(f"该 Run 的租约仍有效（另一个进程正在跑）: {run_id}")

        checkpoint = RunCheckpoint.restore(self.store.latest_checkpoint(run_id))
        sm = StateMachine(state=RunState.THINKING)
        tracker = BudgetTracker(self.budget)
        checkpoint.apply_to(tracker)
        seen = set(checkpoint.seen)
        result = RunResult(
            run_id=run_id,
            state=sm.state,
            session_id=session.session_id,
            tool_results=list(checkpoint.tool_results),
            recovered=True,
        )
        artifacts = ArtifactStore(self.artifacts_dir, run_id) if self.artifacts_dir else None
        in_flight = self.store.in_flight_calls(run_id)

        events.emit(
            EventType.RECOVERY_STARTED,
            previous_state=checkpoint.state,
            steps=checkpoint.steps,
            in_flight=[row["tool"] for row in in_flight],
        )

        try:
            if in_flight:
                # 恢复时只认「有在途副作用」这一种情况：先回到 WAITING_TOOL 再逐个处理，
                # 这是状态机里唯一合法的「待执行」入口。
                self._goto(sm, events, RunState.WAITING_TOOL)
                for row in in_flight:
                    await self._replay_in_flight(row, sm, events, session, result, artifacts)
                self._goto(sm, events, RunState.THINKING)
            self._persist(session, sm, tracker, seen, result)
            return await self._loop(sm, events, session, tracker, result, artifacts, seen=seen)
        except BudgetExceeded as exc:
            result.error = str(exc)
            result.state = self._fail(sm, events, reason=str(exc), code="BUDGET_EXCEEDED")
            self.store.finish_run(run_id, "FAILED", state=str(result.state), error=result.error)
            return self._finish(result, tracker)
        except SimulatedCrash:
            raise
        except Exception as exc:  # noqa: BLE001
            result.error = f"{type(exc).__name__}: {exc}"
            result.state = self._fail(sm, events, reason=result.error, code="INTERNAL_ERROR")
            self.store.finish_run(run_id, "FAILED", state=str(result.state), error=result.error)
            return self._finish(result, tracker)

    async def _replay_in_flight(
        self,
        row: dict[str, Any],
        sm: StateMachine,
        events: EventStream,
        session: Session,
        result: RunResult,
        artifacts: ArtifactStore | None,
    ) -> None:
        """崩溃发生在「执行中」：幂等工具可安全重放，非幂等只能承认未知。"""
        assert self.store is not None
        call = ToolCall(id=row["call_id"], name=row["tool"], args=row["args"])
        try:
            spec = self.tools.get(call.name)
            args = self.tools.validate(call.name, call.args)
        except ToolError as exc:
            outcome = {"tool": call.name, "ok": False, "code": "INVALID_ARGS", "reason": str(exc)}
            self.store.finish_tool_call(row["idem_key"], "FAILED", outcome)
            self._apply_outcome(call, outcome, session, result, artifacts, events, replay_of="recovery")
            return

        if not spec.idempotent:
            outcome = {
                "tool": call.name,
                "ok": False,
                "code": "UNKNOWN_RESULT",
                "reason": "崩溃发生在非幂等执行中，结果未知，需要人工复核",
            }
            self.store.finish_tool_call(row["idem_key"], "FAILED", outcome)
            self._apply_outcome(call, outcome, session, result, artifacts, events, replay_of="recovery")
            return

        events.emit(
            EventType.RECOVERY_REPLAY,
            tool=call.name,
            call_id=call.id,
            args=call.args,
            reason="intent 已落库、result 缺失，幂等工具安全重放",
        )
        if sm.state is not RunState.EXECUTING:
            self._goto(sm, events, RunState.EXECUTING)
        outcome = await self._execute(call, spec, args, events)
        self.store.finish_tool_call(row["idem_key"], "OK" if outcome["ok"] else "FAILED", outcome)
        self._apply_outcome(call, outcome, session, result, artifacts, events, replay_of="recovery")
        self._tools_executed += 1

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
            for decision in _drain_route_decisions(self.llm):
                events.emit(EventType.LLM_ROUTED, **decision.to_payload())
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
                tracker=tracker,
            )
            if suspended:
                return self._finish_suspended(result, session, sm, tracker, seen)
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
            tracker=tracker,
            already_confirmed=True,
        )
        if suspended:
            return self._finish_suspended(result, session, sm, tracker, set())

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
        tracker: BudgetTracker,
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

            decision = self.policy.check(
                spec, args, await self.gateway.snapshot(purpose="policy_check")
            )
            if decision.rejected:
                self._reject(
                    events, session, result, call, decision.reason, "POLICY_DENIED", decision.rule
                )
                continue

            # already_confirmed 只覆盖「用户刚刚确认的那一个调用」（index == 0），
            # 同一批里剩余的调用必须各自重新请求确认。
            confirmed_now = already_confirmed and index == 0
            if decision.need_confirm and not confirmed_now:
                session.begin_pending(
                    PendingConfirmation(
                        call_id=call.id,
                        tool=call.name,
                        args=call.args,
                        reason=decision.reason,
                        risk=spec.risk.value,
                        rule=decision.rule,
                        run_id=result.run_id,
                        remaining=[c.model_dump() for c in calls[index + 1 :]],
                    )
                )
                self._goto(sm, events, RunState.WAITING_CONFIRMATION)
                events.emit(EventType.CONFIRM_REQUESTED, **session.pending.to_payload())  # type: ignore[union-attr]
                return True

            # ---- 幂等：journal 里已有结果就直接复用，不再执行副作用 ----
            key = idem_key(result.run_id, call.name, call.args)
            if self.store is not None:
                cached = self.store.get_tool_call(key)
                if cached is not None and cached["status"] == "OK" and cached["result"]:
                    seen.add(signature)
                    self._apply_outcome(call, cached["result"], session, result, artifacts, events,
                                        replay_of="journal")
                    self._persist(session, sm, tracker, seen, result)
                    continue
                if cached is not None and cached["status"] == "STARTED" and not spec.idempotent:
                    # 非幂等工具「执行中」崩溃：不能猜，交给人复核
                    self._reject(
                        events,
                        session,
                        result,
                        call,
                        "该操作上次执行结果未知，需要人工确认后再处理",
                        "UNKNOWN_RESULT",
                    )
                    continue
                self.store.begin_tool_call(
                    idem_key=key,
                    run_id=result.run_id,
                    call_id=call.id,
                    tool=call.name,
                    args=call.args,
                    risk=spec.risk.value,
                    idempotent=spec.idempotent,
                )
                if self._should_crash("after-intent"):
                    self._crash("after-intent")

            seen.add(signature)
            if sm.state is not RunState.EXECUTING:
                self._goto(sm, events, RunState.EXECUTING)
            outcome = await self._execute(call, spec, args, events)
            result.tool_results.append(outcome)
            if self.store is not None:
                self.store.finish_tool_call(key, "OK" if outcome["ok"] else "FAILED", outcome)

            if outcome["ok"]:
                session.task_state.record_action(_action_summary(call))
                session.record_slot(call.name, call.args)
            else:
                session.task_state.record_failure(
                    f"{call.name}: {outcome.get('reason') or outcome.get('code')}"
                )
            session.history.append(self._tool_message(call, outcome, artifacts, events))

            self._tools_executed += 1
            self._persist(session, sm, tracker, seen, result)
            if self._should_crash("after-result"):
                self._crash("after-result")
        return False

    def _apply_outcome(
        self,
        call: ToolCall,
        outcome: dict[str, Any],
        session: Session,
        result: RunResult,
        artifacts: ArtifactStore | None,
        events: EventStream,
        *,
        replay_of: str,
    ) -> None:
        """复用一份已存在的执行结果（幂等命中 / 崩溃恢复）。"""
        events.emit(
            EventType.TOOL_RESULT,
            call_id=call.id,
            replayed=True,
            replay_of=replay_of,
            **{k: v for k, v in outcome.items() if k != "replayed"},
        )
        result.tool_results.append(outcome)
        if outcome.get("ok"):
            session.task_state.record_action(_action_summary(call))
            session.record_slot(call.name, call.args)
        else:
            session.task_state.record_failure(
                f"{call.name}: {outcome.get('reason') or outcome.get('code')}"
            )
        session.history.append(self._tool_message(call, outcome, artifacts, events))

    # ------------------------------------------------------------ helpers
    async def _ask(self, pack: ContextPack) -> ModelResponse:
        return await self.llm.chat(pack.messages, self.tools.schemas())

    def _persist(
        self,
        session: Session,
        sm: StateMachine,
        tracker: BudgetTracker,
        seen: set[str],
        result: RunResult,
    ) -> None:
        """checkpoint = 会话（含待确认项）+ 逻辑状态 + 预算用量；先落库再继续跑。"""
        if self.store is None:
            return
        self.store.save_session(session)
        checkpoint = RunCheckpoint.capture(
            state=sm.state, tracker=tracker, seen=seen, tool_results=result.tool_results
        )
        self.store.save_checkpoint(result.run_id, checkpoint.to_dict())
        self.store.update_run_state(result.run_id, str(sm.state))
        self.store.heartbeat(result.run_id, self.lease_ttl_s)

    def _finish_suspended(
        self,
        result: RunResult,
        session: Session,
        sm: StateMachine,
        tracker: BudgetTracker,
        seen: set[str],
    ) -> RunResult:
        result.state = sm.state
        result.pending = session.pending.to_payload() if session.pending else None
        self._persist(session, sm, tracker, seen, result)
        if self.store is not None:
            # 等待态是「持久化的等待」，不是失败：重启后仍然等人确认
            self.store.finish_run(
                result.run_id, "WAITING_CONFIRMATION", state=str(sm.state)
            )
        return self._finish(result, tracker)

    def _close_superseded_run(
        self, pending: PendingConfirmation, *, approved: bool, reason: str = ""
    ) -> None:
        """待确认项被「下一轮会话」处理掉了：原 Run 不能一直挂在 WAITING_CONFIRMATION。"""
        if self.store is None or not pending.run_id:
            return
        status = "COMPLETED" if approved else "CANCELLED"
        note = "已由后续会话确认并处理" if approved else (reason or "待确认操作已取消")
        self.store.finish_run(pending.run_id, status, state=status, answer=note)

    def _should_crash(self, mode: str) -> bool:
        if self.crash_plan is None:
            return False
        plan_mode, n = self.crash_plan
        return plan_mode == mode and self._tools_executed == n

    def _crash(self, mode: str) -> None:
        """模拟 kill -9：不 flush、不执行任何清理，验证「只靠已提交事务恢复」。"""
        if self.crash_raises:
            raise SimulatedCrash(mode)
        signal.raise_signal(signal.SIGKILL)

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
        if self.store is not None:
            self._persist(session, sm, tracker, set(), result)
            self.store.finish_run(
                result.run_id,
                "COMPLETED",
                state=str(sm.state),
                answer=answer,
            )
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


def _drain_route_decisions(llm: Any) -> list[Any]:
    """RouterLLM 把路由决策留在自己身上，Runtime 负责写进 trace（模型不该知道事件流）。"""
    drain = getattr(llm, "drain_decisions", None)
    return list(drain()) if callable(drain) else []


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
