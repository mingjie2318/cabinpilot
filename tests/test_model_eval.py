from __future__ import annotations

from pathlib import Path

from cabinpilot.eval.model_eval import (
    ModelPrompt,
    load_prompts,
    main as model_eval_main,
    render_markdown,
    run_model_eval,
)
from cabinpilot.llm.base import Message, ModelResponse, Role, ToolCall, Usage

PROMPTS = Path(__file__).resolve().parents[1] / "eval" / "model_prompts.yaml"


class FakeModel:
    """按关键词决定调哪个工具 —— 用来验证评测器本身（不是真实模型）。"""

    model = "fake-model"

    def __init__(self, mapping: dict[str, str], *, always_text: bool = False) -> None:
        self.mapping = mapping
        self.always_text = always_text

    async def chat(self, messages, tools) -> ModelResponse:
        utterance = next(
            (m.content or "" for m in reversed(messages) if m.role is Role.USER), ""
        )
        usage = Usage(prompt_tokens=10, completion_tokens=5, latency_ms=1.0)
        if self.always_text:
            return ModelResponse(text="我不太明白。", usage=usage, model=self.model)
        for keyword, tool in self.mapping.items():
            if keyword in utterance:
                return ModelResponse(
                    tool_calls=[ToolCall(id="c1", name=tool, args={})], usage=usage, model=self.model
                )
        return ModelResponse(text="我不太明白。", usage=usage, model=self.model)


def test_prompts_file_loads():
    prompts = load_prompts(PROMPTS)
    assert len(prompts) >= 10
    assert any(prompt.expect_tool is None for prompt in prompts)
    assert all(prompt.utterance for prompt in prompts)


async def test_harness_scores_perfect_model():
    prompts = [
        ModelPrompt(id="a", utterance="把空调调到24度", expect_tool="set_ac_temperature"),
        ModelPrompt(id="b", utterance="讲个笑话", expect_tool=None),
    ]
    summary = await run_model_eval(
        FakeModel({"空调": "set_ac_temperature"}), prompts
    )
    assert summary["tool_accuracy"] == 1.0
    assert summary["completed"] == 2


async def test_harness_catches_wrong_tool():
    prompts = [ModelPrompt(id="a", utterance="把空调调到24度", expect_tool="set_ac_temperature")]
    summary = await run_model_eval(FakeModel({}, always_text=True), prompts)
    assert summary["tool_accuracy"] == 0.0
    assert summary["results"][0]["first_tool"] is None


async def test_report_mentions_separate_scope():
    prompts = [ModelPrompt(id="a", utterance="锁车", expect_tool="lock_unlock_door")]
    summary = await run_model_eval(
        FakeModel({"锁车": "lock_unlock_door"}), prompts
    )
    markdown = render_markdown(summary)
    assert "真实模型端到端" in markdown
    assert "分开报" in markdown
    assert "lock_unlock_door" in markdown


def test_main_skips_when_model_is_mock(tmp_path: Path, capsys):
    """没配真实模型时明确跳过，不拿 mock 冒充模型成绩。"""
    code = model_eval_main(["--reports", str(tmp_path)])
    assert code == 0
    assert "跳过模型端到端评测" in capsys.readouterr().out
    assert not (tmp_path / "model-eval.md").exists()
