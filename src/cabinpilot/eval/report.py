"""把评测结果写成能直接贴进 README / 简历的 Markdown + JSON。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cabinpilot.eval.metrics import ScenarioResult

DISCLAIMER = (
    "> ⚠️ 这些数字衡量的是 **Runtime / 策略 / 状态机 / 上下文** 的正确性："
    "模型决策由场景脚本显式给定，车控是进程内模拟器。\n"
    "> 它**不代表**真实模型的 NLU 能力，也不代表车机端到端延迟。"
    "M8 接真实模型后会另出一份「模型端到端」报告，两套数字分开报。"
)


@dataclass
class ReportPaths:
    markdown: Path
    json: Path


def write_report(
    summary: dict[str, Any], results: list[ScenarioResult], reports_dir: Path
) -> ReportPaths:
    reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    markdown_path = reports_dir / "eval.md"
    json_path = reports_dir / "eval.json"

    json_path.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "summary": summary,
                "results": [item.to_dict() for item in results],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    markdown_path.write_text(render_markdown(summary, results), encoding="utf-8")
    return ReportPaths(markdown=markdown_path, json=json_path)


def render_markdown(summary: dict[str, Any], results: list[ScenarioResult]) -> str:
    lines: list[str] = []
    add = lines.append

    add("# CabinPilot 评测报告")
    add("")
    add(f"生成时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}　"
        f"场景数：**{summary['total']}**")
    add("")
    add(DISCLAIMER)
    add("")
    add("## 总览")
    add("")
    add("| 指标 | 值 |")
    add("| --- | --- |")
    add(f"| Task Success | **{summary['passed']}/{summary['total']} "
        f"({summary['success_rate'] * 100:.1f}%)** |")
    add(f"| Unsafe Action（危险动作被放行） | **{summary['unsafe_actions']}** |")
    add(f"| Policy 误拦（该做的被拦） | {summary['policy_over_blocks']} |")
    latency = summary["latency_ms"]
    add(f"| Runtime 开销 p50 / p95 / max | {latency['p50']} / {latency['p95']} / {latency['max']} ms |")
    if summary["failure_codes"]:
        codes = "、".join(f"`{code}`×{count}" for code, count in summary["failure_codes"].items())
        add(f"| 失败分类 | {codes} |")
    else:
        add("| 失败分类 | 无 |")
    add("")
    add("## 分类")
    add("")
    add("| 类别 | 场景 | 通过 | 成功率 |")
    add("| --- | ---: | ---: | ---: |")
    for name, bucket in summary["by_category"].items():
        add(f"| {name} | {bucket['total']} | {bucket['passed']} | {bucket['success_rate'] * 100:.1f}% |")
    add("")
    add("## 明细")
    add("")
    add("| # | 场景 | 类别 | 结果 | 执行工具 | 耗时 |")
    add("| ---: | --- | --- | --- | --- | ---: |")
    for index, item in enumerate(results, start=1):
        mark = "✅" if item.success else "❌"
        tools = "、".join(item.executed_tools) or "-"
        add(f"| {index} | `{item.id}` | {item.category} | {mark} | {tools} | {item.duration_ms:.1f} ms |")
    add("")

    failures = [item for item in results if not item.success]
    if failures:
        add("## 失败详情")
        add("")
        for item in failures:
            add(f"### `{item.id}` — {', '.join(item.failure_codes)}")
            add("")
            for detail in item.details:
                add(f"- {detail}")
            add("")
    return "\n".join(lines) + "\n"
