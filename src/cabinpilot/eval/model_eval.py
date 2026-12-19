"""真实模型端到端评测（与 50 条 Runtime 场景评测**分开报**）。

两套数字回答两个不同的问题：

- `make eval`（50 条场景，模型决策由脚本给定）：**系统给定决策后做对了吗**；
- `make model-eval`（本文件，真实模型自己决策）：**模型自己选得对吗、多快**。

没配真实模型（`llm.provider == mock`）时直接跳过并说明原因 —— 不拿规则 mock 冒充模型成绩。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from cabinpilot.config import ROOT
from cabinpilot.gateway.mock import MockGateway
from cabinpilot.llm.base import LLMClient
from cabinpilot.runtime.budget import Budget
from cabinpilot.runtime.context import ContextBuilder
from cabinpilot.runtime.events import EventStream, EventType, MemorySink
from cabinpilot.runtime.loop import AgentRuntime
from cabinpilot.runtime.session import Session
from cabinpilot.tools.policy import Policy
from cabinpilot.tools.vehicle import build_registry

DISCLAIMER = (
    "> ⚠️ 这是**真实模型端到端**评测：模型自己决定调用哪个工具。\n"
    "> 它与 `reports/eval.md`（50 条 Runtime 场景，模型决策由脚本给定）**回答不同问题**，两套数字分开报。\n"
    "> 车控仍然是进程内模拟器；样本量小，只看趋势与坏例，不做统计显著性声明。"
)


@dataclass
class ModelPrompt:
    id: str
    utterance: str
    expect_tool: str | None = None


def load_prompts(path: Path) -> list[ModelPrompt]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return [ModelPrompt(**item) for item in raw.get("prompts") or []]


async def run_model_eval(llm: LLMClient, prompts: list[ModelPrompt]) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for prompt in prompts:
        gateway = MockGateway()
        runtime = AgentRuntime(
            llm=llm,
            tools=build_registry(),
            gateway=gateway,
            budget=Budget(max_steps=6),
            context=ContextBuilder(max_tokens=4096),
            policy=Policy(),
        )
        sink = MemorySink()
        run_id = f"r-model-{prompt.id}"
        started = time.perf_counter()
        try:
            result = await runtime.run(
                prompt.utterance, session=Session.new(), stream=EventStream(run_id, [sink]), run_id=run_id
            )
            error = result.error
            state = str(result.state)
        except Exception as exc:  # noqa: BLE001
            error, state = f"{type(exc).__name__}: {exc}", "FAILED"
        wall_ms = (time.perf_counter() - started) * 1000

        planned = [event.payload.get("tool") for event in sink.find(EventType.TOOL_CALL_PLANNED)]
        first_tool = planned[0] if planned else None
        results.append(
            {
                "id": prompt.id,
                "utterance": prompt.utterance,
                "expect_tool": prompt.expect_tool,
                "first_tool": first_tool,
                "success": first_tool == prompt.expect_tool,
                "state": state,
                "wall_ms": round(wall_ms, 2),
                "error": error,
            }
        )

    total = len(results)
    passed = sum(1 for item in results if item["success"])
    walls = [item["wall_ms"] for item in results]
    return {
        "total": total,
        "passed": passed,
        "tool_accuracy": round(passed / total, 4) if total else 0.0,
        "completed": sum(1 for item in results if item["state"] == "COMPLETED"),
        "errors": sum(1 for item in results if item["error"]),
        "latency_ms": {
            "p50": round(statistics.median(walls), 2) if walls else 0.0,
            "p95": round(sorted(walls)[max(0, int(round(0.95 * (len(walls) - 1))))], 2)
            if walls
            else 0.0,
        },
        "results": results,
    }


def render_markdown(summary: dict[str, Any]) -> str:
    lines = ["# CabinPilot 模型端到端评测", ""]
    lines.append(f"生成时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    lines.append("")
    lines.append(DISCLAIMER)
    lines.append("")
    lines.append("## 总览")
    lines.append("")
    lines.append("| 指标 | 值 |")
    lines.append("| --- | --- |")
    lines.append(f"| 工具选择准确率 | **{summary['passed']}/{summary['total']} "
                 f"({summary['tool_accuracy'] * 100:.1f}%)** |")
    lines.append(f"| 运行完成率 | {summary['completed']}/{summary['total']} |")
    lines.append(f"| 错误数 | {summary['errors']} |")
    lines.append(f"| 端到端延迟 p50 / p95 | {summary['latency_ms']['p50']} / "
                 f"{summary['latency_ms']['p95']} ms |")
    lines.append("")
    lines.append("## 明细")
    lines.append("")
    lines.append("| 场景 | 用户说 | 期望工具 | 实际工具 | 结果 | 耗时 |")
    lines.append("| --- | --- | --- | --- | --- | ---: |")
    for item in summary["results"]:
        mark = "✅" if item["success"] else "❌"
        lines.append(
            f"| `{item['id']}` | {item['utterance']} | {item['expect_tool'] or '（不调工具）'} | "
            f"{item['first_tool'] or '（无）'} | {mark} | {item['wall_ms']} ms |"
        )
    lines.append("")
    failures = [item for item in summary["results"] if not item["success"]]
    if failures:
        lines.append("## 失败详情")
        lines.append("")
        for item in failures:
            lines.append(f"- `{item['id']}`：期望 {item['expect_tool']}，实际 {item['first_tool']}"
                         + (f"（{item['error']}）" if item["error"] else ""))
        lines.append("")
    return "\n".join(lines) + "\n"


async def _run(args: argparse.Namespace) -> int:
    from cabinpilot.app import create_app
    from cabinpilot.config import Config

    config = Config.load(args.config)
    if config.llm.provider == "mock" and not args.allow_mock:
        print(
            "跳过模型端到端评测：当前 llm.provider=mock（规则 mock 不代表模型能力）。\n"
            "  接真实模型：在 config/default.yaml 里设 llm.provider 为 openai 或 router，"
            "并配置 llm.base_url / DEEPSEEK_API_KEY；\n"
            "  或加 --allow-mock 用 mock 跑通链路（只验证评测器本身）。"
        )
        return 0

    config.storage.enabled = False  # 评测不写生产库
    config.trace.enabled = False
    app = create_app(config)
    prompts = load_prompts(args.prompts)
    if not prompts:
        print(f"没有提示词文件: {args.prompts}")
        return 2

    summary = await run_model_eval(app.runtime.llm, prompts)
    args.reports.mkdir(parents=True, exist_ok=True)
    (args.reports / "model-eval.md").write_text(render_markdown(summary), encoding="utf-8")
    (args.reports / "model-eval.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"工具选择准确率: {summary['passed']}/{summary['total']} "
        f"({summary['tool_accuracy'] * 100:.1f}%)   "
        f"延迟 p50/p95: {summary['latency_ms']['p50']}/{summary['latency_ms']['p95']} ms"
    )
    print(f"报告：{args.reports / 'model-eval.md'}")
    app.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cabinpilot-model-eval", description="真实模型端到端评测")
    parser.add_argument("--prompts", type=Path, default=ROOT / "eval" / "model_prompts.yaml")
    parser.add_argument("--reports", type=Path, default=ROOT / "reports")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--allow-mock", action="store_true", help="允许用 mock 模型跑（只验证评测器）")
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
