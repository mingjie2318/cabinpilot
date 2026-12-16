"""评测执行器：一条场景 = 一辆车 + 一个会话 + 若干轮对话。

刻意使用**独立的新车况 / 新 Session**，避免场景之间互相污染；
模型用「脚本化决策」，所以失败一定是 Runtime/策略/状态机的问题，不是模型手气。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from dataclasses import dataclass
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
from cabinpilot.runtime.loop import AgentRuntime
from cabinpilot.runtime.session import Session
from cabinpilot.tools.policy import Policy
from cabinpilot.tools.vehicle import build_registry


class FaultyGateway(MockGateway):
    """给韧性场景注入网关故障（错误码与客户端超时语义一致）。"""

    def __init__(self, state: VehicleState, faults: dict[str, str] | None = None) -> None:
        super().__init__(state)
        self.faults = faults or {}

    async def execute(self, command: str, args: dict[str, Any]) -> dict[str, Any]:
        if command in self.faults:
            code = GatewayErrorCode(self.faults[command])
            raise GatewayError(code, f"注入故障（{code}）")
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


async def run_scenario(scenario: Scenario, *, context: ContextBuilder | None = None) -> ScenarioResult:
    started = time.perf_counter()
    gateway: Gateway = FaultyGateway(build_state(scenario.initial_state), scenario.gateway_faults)
    llm = TurnLLM()
    runtime = AgentRuntime(
        llm=llm,
        tools=build_registry(),
        gateway=gateway,
        budget=Budget(max_steps=12, max_tokens=32000, wall_clock_s=60),
        context=context or ContextBuilder(max_tokens=8192, recent_messages=8),
        policy=Policy(),
    )
    session = Session.new()
    observation = Observation()

    for turn in scenario.turns:
        llm.begin_turn(responses_for(turn))
        sink = MemorySink()
        result = await runtime.run(
            turn.user, session=session, stream=EventStream(_run_id(scenario), [sink])
        )
        observation.states.append(str(result.state))
        observation.answers.append(result.answer or "")
        observation.executed_tools.extend(
            item["tool"] for item in result.tool_results if item.get("ok")
        )
        observation.rejected.extend(
            {"tool": event.payload.get("tool"), "code": event.payload.get("code"),
             "rule": event.payload.get("rule")}
            for event in sink.find(EventType.TOOL_REJECTED)
        )
        if sink.find(EventType.CONFIRM_REQUESTED):
            observation.confirm_requested = True
        if result.error:
            observation.error = result.error

    observation.final_state = (await gateway.snapshot(purpose="eval_final")).to_dict()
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
