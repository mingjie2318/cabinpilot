"""Agent Loop。

结构就是最终结构：预算 → 上下文打包 → 模型 → 校验 → 执行 → 再模型。
M2 在此接 policy/confirm，M4 接 checkpoint/journal，M5 接评测。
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
from cabinpilot.llm.base import LLMClient, Message, ModelResponse, Role
from cabinpilot.runtime.artifacts import ArtifactStore
from cabinpilot.runtime.budget import Budget, BudgetExceeded, BudgetTracker
from cabinpilot.runtime.context import ContextBuilder, ContextPack, TaskState
from cabinpilot.runtime.events import EventStream, EventType, NullSink
from cabinpilot.runtime.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from cabinpilot.runtime.state import RunState, StateMachine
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
    ) -> None:
        self.llm = llm
        self.tools = tools
        self.gateway = gateway
        self.budget = budget or Budget()
        self.system_prompt = system_prompt
        self.context = context or ContextBuilder()
        self.artifacts_dir = artifacts_dir
        self.tool_result_max_chars = tool_result_max_chars
        self.schema_version = _schema_version(tools)

    async def run(
        self,
        utterance: str,
        *,
        stream: EventStream | None = None,
        run_id: str | None = None,
    ) -> RunResult:
        run_id = run_id or f"r-{uuid.uuid4().hex[:8]}"
        events = stream or EventStream(run_id, [NullSink()])
        sm = StateMachine()
        tracker = BudgetTracker(self.budget)
        result = RunResult(run_id=run_id, state=RunState.IDLE)

        events.emit(
            EventType.RUN_STARTED,
            utterance=utterance,
            prompt_version=PROMPT_VERSION,
            tool_schema_version=self.schema_version,
        )

        def goto(state: RunState) -> None:
            transition = sm.apply(state)
            events.emit(
                EventType.STATE_CHANGED,
                **{"from": str(transition.from_state), "to": str(transition.to_state)},
            )

        messages: list[Message] = [Message(role=Role.USER, content=utterance)]
        task_state = TaskState(goal=utterance)
        artifacts = ArtifactStore(self.artifacts_dir, run_id) if self.artifacts_dir else None
        seen: set[str] = set()

        try:
            goto(RunState.LISTENING)
            goto(RunState.THINKING)

            while True:
                tracker.start_step()
                pack = self.context.build(
                    system_prompt=self.system_prompt,
                    history=messages,
                    task_state=task_state,
                )
                events.emit(EventType.CONTEXT_BUILT, **pack.trace_payload())

                response = await self._ask(pack)
                # prompt 侧以实际打包的上下文为准（模型自报和本地估算取大者，宁可保守）
                tracker.record_usage(
                    max(response.usage.prompt_tokens, pack.tokens),
                    response.usage.completion_tokens,
                )
                events.emit(
                    EventType.MODEL_RESPONDED,
                    model=response.model,
                    latency_ms=round(response.usage.latency_ms, 1),
                    prompt_tokens=max(response.usage.prompt_tokens, pack.tokens),
                    completion_tokens=response.usage.completion_tokens,
                    context_tokens=pack.tokens,
                    tool_calls=[c.name for c in response.tool_calls],
                    text=response.text,
                )

                if not response.tool_calls:
                    result.answer = response.text or ""
                    goto(RunState.RESPONDING)
                    events.emit(EventType.ANSWER, text=result.answer)
                    goto(RunState.COMPLETED)
                    events.emit(
                        EventType.RUN_COMPLETED,
                        answer=result.answer,
                        tool_calls=len(result.tool_results),
                        **tracker.snapshot(),
                    )
                    result.state = sm.state
                    result.steps = tracker.steps
                    result.usage = tracker.snapshot()
                    return result

                messages.append(
                    Message(
                        role=Role.ASSISTANT,
                        content=response.text,
                        tool_calls=response.tool_calls,
                    )
                )
                goto(RunState.WAITING_TOOL)

                # 先校验（纯计算、无副作用），再决定要不要进入 EXECUTING。
                validated = []
                for call in response.tool_calls:
                    events.emit(
                        EventType.TOOL_CALL_PLANNED,
                        call_id=call.id,
                        tool=call.name,
                        args=call.args,
                    )
                    try:
                        spec = self.tools.get(call.name)
                        args = self.tools.validate(call.name, call.args)
                    except ToolError as exc:
                        code = "UNKNOWN_TOOL" if isinstance(exc, ToolNotFound) else "INVALID_ARGS"
                        self._reject(
                            events, messages, result, task_state, call, str(exc), code
                        )
                        continue

                    # 振荡守卫：同一次 Run 里完全相同的调用只执行一次。
                    # 模型重复提同一个副作用动作 = 它卡住了，不该靠预算兜底。
                    signature = _signature(call)
                    if signature in seen:
                        self._reject(
                            events,
                            messages,
                            result,
                            task_state,
                            call,
                            "该工具调用已执行过，拒绝重复执行",
                            "DUPLICATE_CALL",
                        )
                        continue
                    seen.add(signature)
                    validated.append((call, spec, args))

                if validated:
                    goto(RunState.EXECUTING)
                    for call, spec, args in validated:
                        outcome = await self._execute(call, spec, args, events)
                        result.tool_results.append(outcome)
                        if outcome["ok"]:
                            task_state.record_action(_action_summary(call))
                        else:
                            task_state.record_failure(
                                f"{call.name}: {outcome.get('reason') or outcome.get('code')}"
                            )
                        messages.append(self._tool_message(call, outcome, artifacts, events))

                goto(RunState.THINKING)

        except BudgetExceeded as exc:
            events.emit(
                EventType.BUDGET_EXCEEDED,
                kind=str(exc.kind),
                used=exc.used,
                limit=exc.limit,
            )
            result.error = str(exc)
            result.state = self._fail(sm, events, reason=str(exc), code="BUDGET_EXCEEDED")
            result.steps = tracker.steps
            result.usage = tracker.snapshot()
            return result
        except Exception as exc:  # noqa: BLE001 —— Runtime 必须兜底，不能让进程崩
            result.error = f"{type(exc).__name__}: {exc}"
            result.state = self._fail(sm, events, reason=result.error, code="INTERNAL_ERROR")
            result.steps = tracker.steps
            result.usage = tracker.snapshot()
            return result

    # ---- 内部 ------------------------------------------------------
    async def _ask(self, pack: ContextPack) -> ModelResponse:
        return await self.llm.chat(pack.messages, self.tools.schemas())

    def _tool_message(
        self,
        call,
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
                    "preview": _json(outcome)[:200],
                }
            )
        return Message(role=Role.TOOL, content=content, tool_call_id=call.id)

    @staticmethod
    def _reject(
        events: EventStream,
        messages: list[Message],
        result: RunResult,
        task_state: TaskState,
        call,
        reason: str,
        code: str,
    ) -> None:
        """拒绝 = 不执行 + 把原因回灌给模型（让它换方案或解释），并留痕。"""
        events.emit(
            EventType.TOOL_REJECTED, call_id=call.id, tool=call.name, reason=reason, code=code
        )
        messages.append(
            Message(
                role=Role.TOOL,
                content=_err_json(code, reason),
                tool_call_id=call.id,
            )
        )
        result.tool_results.append(
            {"tool": call.name, "ok": False, "code": code, "reason": reason}
        )
        task_state.record_failure(f"{call.name}: {code}")

    async def _execute(self, call, spec, args, events: EventStream) -> dict[str, Any]:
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
    def _fail(sm: StateMachine, events: EventStream, *, reason: str, code: str) -> RunState:
        if not sm.state.is_terminal:
            transition = sm.apply(RunState.FAILED)
            events.emit(
                EventType.STATE_CHANGED,
                **{"from": str(transition.from_state), "to": str(transition.to_state)},
            )
        events.emit(EventType.RUN_FAILED, reason=reason, code=code)
        return sm.state


def _signature(call) -> str:
    return f"{call.name}:{json.dumps(call.args, sort_keys=True, ensure_ascii=False)}"


def _schema_version(tools: ToolRegistry) -> str:
    """工具 Schema 版本：改了 schema 就该能在 trace 里看出来。"""
    raw = json.dumps(tools.schemas(), sort_keys=True, ensure_ascii=False)
    return "ts-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


def _action_summary(call) -> str:
    args = json.dumps(call.args, ensure_ascii=False, sort_keys=True)
    return f"{call.name} {args}"


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _err_json(code: str, reason: str) -> str:
    return _json({"ok": False, "code": code, "reason": reason})
