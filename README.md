# CabinPilot

> **端侧优先的车载语音 Agent**：在弱网/断网、强安全约束下，把「说一句话」变成「跨域完成一串车控/导航/媒体任务」，并且可恢复、可审计、可评测。

这不是「接个大模型 API 的聊天机器人」，重点在 Runtime：**状态机、工具 Schema 与安全门控、幂等与断点恢复、端云路由、评测闭环**。

当前进度：**M3（真实车控边界：C++17 网关 + Unix Socket + 故障注入）**。路线图见 [ARCHITECTURE.md](ARCHITECTURE.md)。

---

## 为什么值得看

| 常见做法 | 这里的做法 |
| --- | --- |
| Prompt 里写「不要危险操作」 | 安全判定在代码里：JSON Schema + 车况策略 + 网关二次校验（fail-closed） |
| 让模型直接调函数 | 模型只输出**意图**，Runtime 决定能不能执行、要不要确认、执行几次 |
| 循环跑飞靠重试 | 三重预算熔断（步数/token/墙钟）+ 同签名调用只执行一次的振荡守卫 |
| 「我觉得效果不错」 | 场景化评测集：期望终态 + 禁止动作 + 失败分类（M5 起） |
| 只能在有网有 key 时演示 | `provider=mock` 时全链路离线确定性可跑，单测/演示/评测都用它 |

## 安全门控：模型不在关键路径上

```
LLM ──提议 ToolCall──▶ Schema 校验 ──▶ Policy（代码）──▶ Executor ──▶ 网关二次校验
                        │                 │                            │
                     INVALID_ARGS     POLICY_DENIED / 需确认          SAFETY_VIOLATION
```

- **L0 只读 / L1 舒适 / L2 需确认 / L3 语音不执行**：`risk` 是运行时输入，不是注释。
- 行驶中开门锁 → **直接拒绝**；行驶中开窗 → **确认 + 说明风噪风险**；夹限值网关再拦一次。
- 确认后**重跑策略**（车况可能变了），但用户刚确认的同一调用不重复问。
- 每次拒绝/确认都有 `rule` 字段（`window_while_driving` 等），评测能按规则归因。

## 快速开始

```bash
make setup                 # uv 创建 .venv（Python 3.11）并安装依赖
make test                  # 92 个单测（含 12 个跑真实 C++ 网关进程的协议/故障/端到端测试）
make demo                  # 10 轮演示：多轮继承 + 确认 + 行驶门控（进程内 mock 车控）
make gateway               # 编译 C++ 网关（零第三方依赖，离线可编）
make gateway-demo          # 同一套 10 轮演示，但车控走真实进程边界

make run Q="把空调调到24度"  # 单轮
```

输出分两路：**stderr 是 trace**（状态迁移/模型/工具/预算），**stdout 是结构化结果**，同时每次 Run 落一个 `traces/<run_id>.jsonl`：

```
▶ run_started        {"utterance": "把空调调到24度", "prompt_version": "p0"}
· state_changed      {"from": "IDLE", "to": "LISTENING"}
· state_changed      {"from": "LISTENING", "to": "THINKING"}
🧠 model_responded    {"tool_calls": ["set_ac_temperature"], ...}
→ tool_call_planned  {"tool": "set_ac_temperature", "args": {"zone": "driver", "celsius": 24}}
· state_changed      {"from": "THINKING", "to": "WAITING_TOOL"}
· state_changed      {"from": "WAITING_TOOL", "to": "EXECUTING"}
← tool_result        {"ok": true, "data": {"zone": "driver", "ac": {"celsius": 24.0, "fan": 1}}}
💬 answer            {"text": "主驾已调到 24°C。"}
✔ run_completed      {"steps": 2, "tokens": 591, "elapsed_s": 0.001}
```

## 架构

```
CLI / (M6) Web HMI ── SSE
        │
┌───────▼───────────────────────────────────────────────┐
│ Agent Runtime (Python 3.11)                           │
│  state.py     状态机：谁能进下一步，模型说了不算        │
│  budget.py    三重预算熔断                              │
│  context.py   分层组装 + 压缩（结构化状态兜底）          │
│  tokens.py    token 计量（M8 换真 tokenizer）           │
│  artifacts.py 大结果外置（内容 hash 命名）              │
│  session.py   跨轮会话：TaskState + 待确认项 + 槽位      │
│  loop.py      上下文 → 模型 → 校验 → 策略 → 执行 → 再模型│
│  events.py    EventStream → trace.jsonl / SSE / 测试     │
│  (M4) checkpoint.py 幂等 + 断点恢复                    │
├───────────────────────────────────────────────────────┤
│ tools/registry.py  JSON Schema 校验（pydantic，extra=forbid）│
│ tools/policy.py    纯函数门控：L0–L3 + 车况 + 二次确认   │
│ tools/vehicle.py   10 个工具（薄翻译层）                 │
├───────────────────────────────────────────────────────┤
│ llm/  mock（现在） → openai-compatible / llama.cpp（M8）│
│ gateway/ mock（进程内） | Unix Socket → C++17 网关      │
└───────────────────────────────────────────────────────┘
```

## C++ 车控网关（M3）

网关是「Agent 的最后一公里」：真实车控不是 REST API，而是状态化、实时、安全关键的信号系统。

```
Python Runtime ──JSONL / Unix Socket──▶ C++17 Gateway ──▶ 车辆状态机
   （决策/策略）                          （校验/限流/审计/故障注入）
```

- **零第三方依赖**：自带 `json_mini.h`（~300 行，覆盖协议子集 + `\uXXXX`/代理对），只需 `clang++`，`make gateway` 不联网。
- **协议**：一行一个 JSON，同连接可连续发；错误码 `INVALID_ARGS / SAFETY_VIOLATION / UNSUPPORTED / UNAVAILABLE`。
- **第二道防线**：行驶中开窗硬上限 30%、门锁需 P 挡、座椅加热需有人——上层校验被绕过也拦得住。
- **故障注入**：`--fault-on set_ac --fault-kind timeout|disconnect|error`、`--latency-ms`，用来实测 Runtime 的超时/降级路径（不是只写在设计里）。
- **语义对齐测试**：同一组非法命令发给 mock 与 C++ 网关，断言两边给同一个错误码（`test_mock_and_cpp_gateway_agree_on_semantics`）。

### 上下文：压缩丢过程，不丢事实

```
system prompt            不压缩
【任务状态】              不压缩  ← 目标/用户约束/已执行/待确认/失败原因
memory / RAG              最先丢（M8/M9 接入）
早期对话结构化摘要         用户说过什么 + 调过哪些工具
最近 8 条消息              逐字保留
```

超预算（默认 8192 × 0.7 ≈ 5.7k）时按顺序牺牲：丢 RAG → 丢 memory → 丢摘要 → 工具结果占位（**保留最新一条**）→ 只留最近 2 条 → 结果截断到 120 字；仍超则 `over_budget=true` 写进 trace，不假装成功。

工具结果 > 2000 字符直接外置成 artifact（内容 hash 命名），上下文只留 `{artifact_id, tool, note, preview}`。

设计取舍与不变式写在 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 目录

```
src/cabinpilot/
  config.py         配置单一来源（config/default.yaml）
  app.py            依赖装配（显式工厂，无 DI 框架）
  cli.py            命令行入口
  runtime/          state / budget / events / loop / prompts / context / tokens / artifacts / session
  tools/            schemas / registry / policy / vehicle（10 个工具）
  llm/              base（协议）/ mock
  gateway/          base（协议）/ mock（进程内）/ client（Unix Socket）
gateway/            Makefile + src/main.cpp + src/json_mini.h（C++17，零依赖）
scripts/            demo-gateway.sh（起网关 → 跑同一套演示 → 收尾）
config/             默认配置 + mock 演示脚本
tests/              92 个单测：状态机、预算、Schema、策略、会话/确认、网关协议/故障、上下文、artifact、端到端 loop
```

## 路线图

| 里程碑 | 内容 | 状态 |
| --- | --- | --- |
| M0 | 骨架 + 契约 + 状态机 + mock 全链路 | ✅ |
| M1 | 上下文分层/压缩 + artifact 外置 + trace 增强 | ✅ |
| M2 | Session 跨轮 + 10 个工具 + L0–L3 策略门控 + 二次确认 | ✅ |
| M3 | C++17 车控网关（Unix Socket、零依赖 JSON、故障注入） | ✅ |
| M4 | SQLite + 幂等键 + `kill -9` 断点恢复 | 待做 |
| M5 | 20 条场景评测 + 失败分类 → `make eval` | 待做 |
| M6 | Web HMI（车况卡片 + Trace 面板）+ 演示视频 | 待做 |
| M7 | 50 条场景 + 对抗/注入 + 迭代 | 待做 |
| M8 | llama.cpp + Qwen3-4B + 端云路由 + 离线降级 | 待做 |
| M9 | RAG 手册问答 / MCP server / 语音（按时间取舍） | 待做 |

## 已知限制（写清楚比藏起来好）

- **网关是车控模拟器，不是真实 CAN/SOA**：没有 CAN 帧、没有 ISO 26262 功能安全、没有 MCU 实时性；它的价值是「同样的状态/校验/故障语义」。
- `preset` 是调试口子（`--no-preset` 可关），真实网关不会有。
- **Session 只在内存**：「已确认/待确认」与历史杀进程就丢；跨重启恢复是 M4。
- **确认/取消是词表分类**（`classify_confirmation`），不是意图模型；保守策略是「拿不准就不算确认」。M8 可换小模型分类。
- **多轮槽填充靠模型理解上下文**（「副驾也一样」）；mock 用 `inherit_tool` 规则模拟，**不代表真实模型能力**。
- 上下文 memory / RAG 层接口留好了，但还没有内容源（M8/M9）；`answer_from_manual` 目前返回占位答案。
- token 计量是估算（中文字数 ≈ token），不是真 tokenizer；够做预算，不够做成本结算。
- 网关单机、无鉴权/TLS（本地 Unix Socket）；量产需要权限隔离与签名。
- 没有延迟/成功率数字——等 M5 有评测集再填，不先编。
