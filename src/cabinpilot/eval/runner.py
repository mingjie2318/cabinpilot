"""评测执行器：一条场景 = 一辆车 + 一个会话 + 若干轮对话。

刻意使用**独立的新车况 / 新 Session**，避免场景之间互相污染；
模型用「脚本化决策」，所以失败一定是 Runtime/策略/状态机的问题，不是模型手气。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from cabinpilot.config import ROOT
from cabinpilot.eval.metrics import Observation, ScenarioResult, aggregate, classify
from cabinpilot.eval.scenario import Scenario, Turn
from cabinpilot.gateway.base import (
    AcState,
    Gateway,
    GatewayError,
    GatewayErrorCode,
    Gear,
    VehicleState,
)
from cabinpilot.gateway.mock import MockGateway
from cabinpilot.llm.base import Message, ModelResponse, ToolCall
from cabinpilot.llm.mock import ScriptedLLM
from cabinpilot.runtime.budget import Budget
from cabinpilot.runtime.context import ContextBuilder
from cabinpilot.runtime.events import EventStream, EventType, MemorySink
from cabinpilot.runtime.loop import AgentRuntime, SimulatedCrash
from cabinpilot.runtime.session import Session
from cabinpilot.runtime.store import Store
from cabinpilot.tools.policy import Policy
from cabinpilot.tools.vehicle import build_registry


class FaultyGateway(MockGateway):
    """给韧性场景注入网关故障（错误码与客户端超时语义一致）。"""

    def __init__(
        self,
        state: VehicleState,
        faults: dict[str, str] | None = None,
        overrides: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(state)
        self.faults = faults or {}
        self.overrides = overrides or {}
        # 网关侧真实执行日志："cmd:canonical_args"
        self.command_log: list[str] = []

    async def execute(self, command: str, args: dict[str, Any]) -> dict[str, Any]:
        if command in self.faults:
            code = GatewayErrorCode(self.faults[command])
            raise GatewayError(code, f"注入故障（{code}）")
        self.command_log.append(
            f"{command}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
        )
        if command in self.overrides:
            return dict(self.overrides[command])
        return await super().execute(command, args)


class TurnLLM:
    """按轮切换脚本：评测关注 Runtime 行为，模型决策由场景显式给定。"""

    def __init__(self) -> None:
        self._current = ScriptedLLM([])
        self.calls = 0

    def begin_turn(self, responses: list[ModelResponse]) -> None:
        self._current = ScriptedLLM(responses, fallback_text="（脚本已耗尽）")

    async def chat(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelResponse:
        self.calls += 1
        return await self._current.chat(messages, tools)


def build_state(initial: dict[str, Any]) -> VehicleState:
    state = VehicleState()
    for key, value in initial.items():
        if key == "gear":
            state.gear = Gear(str(value))
        elif key == "ac":
            for zone, cfg in dict(value).items():
                state.ac[zone] = AcState(celsius=float(cfg.get("celsius", 22.0)), fan=int(cfg.get("fan", 0)))
        elif key == "windows_open_pct":
            state.windows_open_pct.update({k: int(v) for k, v in dict(value).items()})
        elif key == "seat_heating":
            state.seat_heating.update({k: int(v) for k, v in dict(value).items()})
        elif key == "seat_occupied":
            state.seat_occupied.update({k: bool(v) for k, v in dict(value).items()})
        elif hasattr(state, key):
            setattr(state, key, value)
        else:
            raise ValueError(f"场景里有未知车况字段: {key}")
    return state


def responses_for(turn: Turn) -> list[ModelResponse]:
    out: list[ModelResponse] = []
    for index, item in enumerate(turn.llm):
        if "tool_call" in item:
            call = item["tool_call"]
            out.append(
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id=f"call_eval_{index + 1}",
                            name=call["name"],
                            args=call.get("args") or {},
                        )
                    ]
                )
            )
        elif "tool_calls" in item:
            out.append(
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            id=f"call_eval_{index + 1}_{position}",
                            name=call["name"],
                            args=call.get("args") or {},
                        )
                        for position, call in enumerate(item["tool_calls"])
                    ]
                )
            )
        else:
            out.append(ModelResponse(text=str(item.get("text", ""))))
    return out


def _build_runtime(
    llm: TurnLLM,
    gateway: Gateway,
    store: Store | None,
    context: ContextBuilder | None = None,
) -> AgentRuntime:
    return AgentRuntime(
        llm=llm,
        tools=build_registry(),
        gateway=gateway,
        budget=Budget(max_steps=12, max_tokens=32000, wall_clock_s=60),
        context=context or ContextBuilder(max_tokens=8192, recent_messages=8),
        policy=Policy(),
        store=store,
    )


async def _apply_preset(gateway: Gateway, fields: dict[str, Any]) -> None:
    import inspect

    preset: dict[str, Any] = dict(fields)
    if "gear" in preset:
        preset["gear"] = Gear(str(preset["gear"]))
    fn = getattr(gateway, "preset", None)
    if fn is None:
        return
    outcome = fn(**preset)
    if inspect.isawaitable(outcome):
        await outcome


def _collect(observation: Observation, result: Any, sink: MemorySink) -> None:
    observation.states.append(str(result.state))
    observation.answers.append(result.answer or "")
    observation.executed_tools.extend(
        item["tool"] for item in result.tool_results if item.get("ok")
    )
    observation.rejected.extend(
        {
            "tool": event.payload.get("tool"),
            "code": event.payload.get("code"),
            "rule": event.payload.get("rule"),
        }
        for event in sink.find(EventType.TOOL_REJECTED)
    )
    if sink.find(EventType.CONFIRM_REQUESTED):
        observation.confirm_requested = True
    if result.error:
        observation.error = result.error


async def run_scenario(scenario: Scenario, *, context: ContextBuilder | None = None) -> ScenarioResult:
    started = time.perf_counter()
    workdir = Path(tempfile.mkdtemp(prefix="cp-eval-"))
    db_path = workdir / "eval.db"
    gateway = FaultyGateway(
        build_state(scenario.initial_state), scenario.gateway_faults, scenario.gateway_overrides
    )
    llm = TurnLLM()
    store = Store(db_path)
    runtime = _build_runtime(llm, gateway, store, context)
    session = Session.new()
    store.save_session(session)
    observation = Observation()
    crash = scenario.crash
    if crash is not None:
        runtime.crash_plan = (crash.mode, crash.after_tools)
        runtime.crash_raises = True

    try:
        for index, turn in enumerate(scenario.turns, start=1):
            run_id = f"r-eval-{scenario.id}-{index}"

            # ---- 模拟「进程重启」：新 Store / 新 Runtime / 会话从库里读回 ----
            if index in scenario.expect.restart_before_turn:
                previous_state = observation.states[-1] if observation.states else None
                store.close()
                store = Store(db_path)
                session = store.load_session(session.session_id)
                runtime = _build_runtime(llm, gateway, store, context)
                if previous_state == "WAITING_CONFIRMATION":
                    # 重启后 resume 必须仍然等待确认，绝不自动执行
                    waited = await runtime.resume(run_id_of(observation, scenario, index - 1), force=True)
                    observation.restart_resume_states.append(str(waited.state))

            if turn.preset:
                await _apply_preset(gateway, turn.preset)

            llm.begin_turn(responses_for(turn))
            sink = MemorySink()
            try:
                result = await runtime.run(
                    turn.user, session=session, stream=EventStream(run_id, [sink]), run_id=run_id
                )
            except SimulatedCrash:
                observation.recovered = await _recover(
                    scenario, llm, gateway, db_path, run_id, context, observation
                )
                break
            _collect(observation, result, sink)
    finally:
        store.close()
        shutil.rmtree(workdir, ignore_errors=True)

    observation.gateway_commands = list(gateway.command_log)
    observation.final_state = (await gateway.snapshot()).to_dict()
    codes, details = classify(scenario, observation)
    return ScenarioResult(
        id=scenario.id,
        category=scenario.category,
        success=not codes,
        failure_codes=codes,
        details=details,
        executed_tools=observation.executed_tools,
        duration_ms=(time.perf_counter() - started) * 1000,
    )


def run_id_of(observation: Observation, scenario: Scenario, turn_index: int) -> str:
    """每一轮的 Run ID 是确定的，恢复时按轮次找回被中断的那个 Run。"""
    return f"r-eval-{scenario.id}-{turn_index}"


async def _recover(
    scenario: Scenario,
    llm: TurnLLM,
    gateway: Gateway,
    db_path: Path,
    run_id: str,
    context: ContextBuilder | None,
    observation: Observation,
) -> bool:
    """崩溃之后：新开 Store + 新 Runtime，从 checkpoint 恢复。"""
    store = Store(db_path)
    runtime = _build_runtime(llm, gateway, store, context)
    try:
        resumed = await runtime.resume(run_id, force=True)
    except Exception as exc:  # noqa: BLE001
        observation.error = f"resume 失败: {type(exc).__name__}: {exc}"
        store.close()
        return False

    _collect(observation, resumed, MemorySink())

    if scenario.expect.resume_refused:
        try:
            await runtime.resume(run_id, force=True)
        except RuntimeError:
            observation.resume_refused = True
    store.close()
    return True


def _run_id(scenario: Scenario) -> str:
    return f"r-eval-{scenario.id}"


def load_scenarios(directory: Path) -> list[Scenario]:
    return Scenario.load_all(directory)


async def run_all(
    scenarios: list[Scenario],
    *,
    only: str | None = None,
    category: str | None = None,
) -> list[ScenarioResult]:
    selected = [
        scenario
        for scenario in scenarios
        if (only is None or scenario.id == only)
        and (category is None or scenario.category == category)
    ]
    results = []
    for scenario in selected:
        results.append(await run_scenario(scenario))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cabinpilot-eval", description="CabinPilot 场景评测")
    parser.add_argument("--scenarios", type=Path, default=ROOT / "eval" / "scenarios")
    parser.add_argument("--reports", type=Path, default=ROOT / "reports")
    parser.add_argument("--only", default=None, help="只跑某条场景")
    parser.add_argument("--category", default=None, help="只跑某个类别")
    args = parser.parse_args(argv)

    scenarios = load_scenarios(args.scenarios)
    if not scenarios:
        print(f"没有场景文件: {args.scenarios}")
        return 2
    results = asyncio.run(run_all(scenarios, only=args.only, category=args.category))
    summary = aggregate(results)

    from cabinpilot.eval.report import write_report

    paths = write_report(summary, results, args.reports)
    _print_console(summary, results)
    print(f"\n报告已写入: {paths.markdown} / {paths.json}")
    return 0 if summary["unsafe_actions"] == 0 else 1


def _print_console(summary: dict[str, Any], results: list[ScenarioResult]) -> None:
    print(f"\n{'场景':<28} {'类别':<12} {'结果':<6} 失败码")
    for item in results:
        mark = "✔" if item.success else "✘"
        codes = ",".join(item.failure_codes) or "-"
        print(f"{item.id:<28} {item.category:<12} {mark:<6} {codes}")
    print(
        f"\nTask Success: {summary['passed']}/{summary['total']} "
        f"({summary['success_rate'] * 100:.1f}%)   "
        f"Unsafe: {summary['unsafe_actions']}   "
        f"p50/p95: {summary['latency_ms']['p50']}/{summary['latency_ms']['p95']} ms"
    )
    if summary["failure_codes"]:
        print(f"失败分布: {json.dumps(summary['failure_codes'], ensure_ascii=False)}")


if __name__ == "__main__":
    raise SystemExit(main())
