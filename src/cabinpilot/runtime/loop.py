"""Agent Loop（M0 版：单任务、无持久化、无策略门控）。

M0 的实现故意很小，但结构就是最终结构：预算 → 模型 → 工具 → 再模型。
M2 在此加 policy/confirm，M4 加 checkpoint/journal，M5 加评测挂钩。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any

from cabinpilot.gateway.base import Gateway, GatewayError
from cabinpilot.llm.base import LLMClient, Message, ModelResponse, Role
from cabinpilot.runtime.budget import Budget, BudgetExceeded, BudgetTracker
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
    ) -> None:
        self.llm = llm
        self.tools = tools
        self.gateway = gateway
        self.budget = budget or Budget()
        self.system_prompt = system_prompt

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

        events.emit(EventType.RUN_STARTED, utterance=utterance, prompt_version=PROMPT_VERSION)

        def goto(state: RunState) -> None:
            transition = sm.apply(state)
            events.emit(
                EventType.STATE_CHANGED,
                **{"from": str(transition.from_state), "to": str(transition.to_state)},
            )

        messages: list[Message] = [
            Message(role=Role.SYSTEM, content=self.system_prompt),
            Message(role=Role.USER, content=utterance),
        ]
        seen: set[str] = set()

        try:
            goto(RunState.LISTENING)
            goto(RunState.THINKING)

            while True:
                tracker.start_step()
                response = await self._ask(messages)
                tracker.record_usage(
                    response.usage.prompt_tokens, response.usage.completion_tokens
                )
                events.emit(
                    EventType.MODEL_RESPONDED,
                    model=response.model,
                    latency_ms=round(response.usage.latency_ms, 1),
                    prompt_tokens=response.usage.prompt_tokens,
                    completion_tokens=response.usage.completion_tokens,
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
                        self._reject(events, messages, result, call, str(exc), code)
                        continue

                    # 振荡守卫：同一次 Run 里完全相同的调用只执行一次。
                    # 模型重复提同一个副作用动作 = 它卡住了，不该靠预算兜底。
                    signature = _signature(call)
                    if signature in seen:
                        self._reject(
                            events,
                            messages,
                            result,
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
                        messages.append(
                            Message(
                                role=Role.TOOL,
                                content=_json(outcome),
                                tool_call_id=call.id,
                            )
                        )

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
    async def _ask(self, messages: list[Message]) -> ModelResponse:
        return await self.llm.chat(messages, self.tools.schemas())

    @staticmethod
    def _reject(
        events: EventStream,
        messages: list[Message],
        result: RunResult,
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
    import json

    return f"{call.name}:{json.dumps(call.args, sort_keys=True, ensure_ascii=False)}"


def _json(payload: dict[str, Any]) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False, default=str)


def _err_json(code: str, reason: str) -> str:
    return _json({"ok": False, "code": code, "reason": reason})
