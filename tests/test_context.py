from __future__ import annotations

import json

from cabinpilot.llm.base import Message, Role
from cabinpilot.runtime.artifacts import ArtifactStore
from cabinpilot.runtime.context import (
    ContextBuilder,
    TaskState,
    _stub_tool_results,
    summarize_older,
)
from cabinpilot.runtime.tokens import TokenCounter, estimate_tokens


def user(text: str) -> Message:
    return Message(role=Role.USER, content=text)


def assistant(text: str) -> Message:
    return Message(role=Role.ASSISTANT, content=text)


def tool(content: str) -> Message:
    return Message(role=Role.TOOL, content=content, tool_call_id="c1")


def tool_result(tool_name: str = "get_vehicle_state", payload: str = "x" * 2000) -> Message:
    return tool(json.dumps({"tool": tool_name, "ok": True, "data": payload}, ensure_ascii=False))


# ---------------------------------------------------------------- tokens
def test_token_estimate_counts_cjk_as_one_token():
    assert estimate_tokens("你好世界") == 4
    assert estimate_tokens("hello world") == 3  # 11 个 ASCII 字符 / 4 向上取整
    assert estimate_tokens(None) == 0


def test_counter_includes_role_overhead():
    counter = TokenCounter()
    assert counter.count_message(user("你好")) == 4 + 2


# ---------------------------------------------------------------- layers
def test_layer_order_system_then_task_state_then_recent():
    builder = ContextBuilder(max_tokens=8192, recent_messages=4)
    history = [
        user("我有点冷"),
        assistant("要调到 24°C 吗？"),
        user("嗯，24 度"),
        assistant("主驾已调到 24°C。"),
    ]
    pack = builder.build(
        system_prompt="SYS", history=history, task_state=TaskState(goal="调空调")
    )

    assert pack.messages[0].content == "SYS"
    assert pack.messages[1].content.startswith("【任务状态】")
    assert "目标：调空调" in pack.messages[1].content
    assert pack.messages[-1].content == "主驾已调到 24°C。"
    assert not pack.dropped
    assert set(pack.layers) == {"system", "memory", "rag", "summary", "recent"}


def test_older_messages_become_structural_summary():
    builder = ContextBuilder(max_tokens=100_000, recent_messages=2)
    history = [user("我有点冷"), assistant("要调到 24°C 吗？"), user("嗯"), assistant("好了")]
    pack = builder.build(system_prompt="SYS", history=history, task_state=TaskState(goal="调温"))

    summaries = [m.content for m in pack.messages if m.content and "早期对话摘要" in m.content]
    assert len(summaries) == 1
    assert "我有点冷" in summaries[0]
    # 最近两条逐字保留
    assert pack.messages[-2].content == "嗯"
    assert pack.messages[-1].content == "好了"


def test_summarize_older_collects_users_and_tool_names():
    older = [
        user("导航去虹桥"),
        tool(json.dumps({"tool": "navigate_to", "ok": True})),
        user("导航去虹桥"),  # 去重
    ]
    text = summarize_older(older)
    assert text.count("导航去虹桥") == 1
    assert "navigate_to" in text


# ---------------------------------------------------------------- compression
def test_task_state_survives_compression():
    """压缩可以丢聊天记录，但用户约束/已执行动作必须在。"""
    builder = ContextBuilder(max_tokens=300, recent_messages=2)
    state = TaskState(goal="把车内调舒服")
    state.record_constraint("主驾 24°C")
    state.record_action("set_ac_temperature {driver, 24}")

    history = []
    for i in range(20):
        history.append(user(f"第 {i} 句废话：今天天气怎么样我也想随便聊聊顺便问问路况"))
        history.append(tool_result("get_vehicle_state", "y" * 800))

    pack = builder.build(system_prompt="SYS", history=history, task_state=state)

    rendered = "\n".join(m.content or "" for m in pack.messages)
    assert "【任务状态】" in rendered
    assert "主驾 24°C" in rendered
    assert "已执行：set_ac_temperature" in rendered
    assert pack.dropped, "应该发生了压缩"
    assert not pack.over_budget, f"压缩后仍超预算: {pack.tokens}/{pack.budget}"


def test_compression_preserves_recent_user_turn():
    builder = ContextBuilder(max_tokens=400, recent_messages=6)
    history = [tool_result("get_vehicle_state", "z" * 2000) for _ in range(4)]
    history.append(user("最后一句：副驾也一样"))

    pack = builder.build(system_prompt="SYS", history=history, task_state=TaskState(goal="同步"))
    assert pack.messages[-1].content == "最后一句：副驾也一样"


def test_stub_keeps_latest_tool_result_intact():
    """最新的工具结果是「最新证据」，压缩时最后才动它。"""
    messages = [tool_result("a"), tool_result("b")]
    _stub_tool_results(messages, keep_last=True)

    assert '"omitted"' in messages[0].content
    assert '"tool": "b"' in messages[1].content
    assert len(messages[1].content) > 2000


def test_over_budget_is_reported_not_hidden():
    builder = ContextBuilder(max_tokens=40, recent_messages=2)
    pack = builder.build(
        system_prompt="S" * 600, history=[user("你好")], task_state=TaskState(goal="x")
    )
    assert pack.over_budget
    assert pack.tokens > pack.budget
    assert pack.messages[0].content.startswith("S")


# ---------------------------------------------------------------- artifacts
def test_artifact_store_roundtrip(tmp_path):
    store = ArtifactStore(tmp_path, "r-test")
    payload = {"tool": "get_vehicle_state", "data": {"speed_kmh": 0, "ac": {"driver": 24}}}
    artifact = store.put("tool_result", payload)

    assert artifact.path.exists()
    assert artifact.size > 0
    assert store.load(artifact.path) == payload
    assert artifact.path.read_text(encoding="utf-8")


def test_artifact_id_is_content_addressed(tmp_path):
    store = ArtifactStore(tmp_path, "r-test")
    a = store.put("tool_result", {"x": 1})
    b = store.put("tool_result", {"x": 1})
    assert a.artifact_id == b.artifact_id
    assert a.sha256 == b.sha256
    assert a.path == b.path
    assert store.list() == [a.path]
