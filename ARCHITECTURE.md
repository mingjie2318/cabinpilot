# ARCHITECTURE

> 目标：**把「模型会说话」和「系统能安全地把事做成」分开。** 本文只写契约、不变式和取舍；实现细节看代码。

## 1. 分层与职责

| 层 | 能做 | **不能**做 |
| --- | --- | --- |
| LLM | 决策下一步、产出工具调用意图、组织语言 | 执行工具、读写车控、跳过策略 |
| Runtime | 上下文、预算、状态、校验、门控、恢复、审计 | 直接改车辆信号 |
| Tool Registry | 参数 Schema 校验、风险/幂等元数据 | 判断车况是否允许 |
| Policy（M2） | 车况门控、风险分级、是否需要确认 | 执行 |
| Executor（M4） | 幂等键、重试、超时、审计 | 决定业务语义 |
| Gateway | 维护车辆状态、二次校验、限流、审计 | 理解自然语言 |

**核心不变式（面试就讲这几条）**

1. **LLM 不在安全关键路径上。** 它只能产出 `ToolCall` 意图；执行需通过 Schema → Policy → Gateway 三道关。
2. **策略在代码里，不在 Prompt 里。** `tools/policy.py` 是纯函数，可单测，可回放。
3. **状态由状态机决定，UI 只订阅事件。** 任何一步迁移都落 event + trace。
4. **副作用只执行一次。** M0 用「同签名只执行一次」的振荡守卫；M4 换成 `idempotency_key` + 结果日志 + checkpoint。
5. **失败必须 fail-closed。** 校验不过 → 拒绝；网关错 → 不假装成功；预算耗尽 → `FAILED` 而不是继续跑。

## 2. 状态机

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> LISTENING
    LISTENING --> THINKING
    LISTENING --> IDLE
    THINKING --> WAITING_TOOL
    THINKING --> WAITING_CONFIRMATION
    THINKING --> RESPONDING
    THINKING --> BLOCKED
    WAITING_TOOL --> EXECUTING
    WAITING_TOOL --> THINKING
    EXECUTING --> THINKING
    EXECUTING --> WAITING_CONFIRMATION
    WAITING_CONFIRMATION --> EXECUTING
    WAITING_CONFIRMATION --> THINKING
    WAITING_CONFIRMATION --> RESPONDING
    RESPONDING --> COMPLETED
    RESPONDING --> IDLE
    COMPLETED --> [*]
```

- **终态**：`COMPLETED / CANCELLED / FAILED / BLOCKED`，无出边（用户再说一句 = 新的 Run）。
- **任何非终态**都可以进入 `CANCELLED`（用户说「算了」/断连）或 `FAILED`（预算、内部错误）。
- `WAITING_CONFIRMATION` 是**可恢复等待态**，不是失败：重启后仍然等用户，不会自动执行。
- `WAITING_TOOL → THINKING`：模型提了工具调用但全被参数校验拒绝时，不发生执行。

代码：`runtime/state.py`，`tests/test_state.py` 覆盖全部合法/非法迁移。

## 3. 事件与 Trace

所有可观测行为都是 `Event(run_id, seq, ts, type, payload)`：

| type | 用途 |
| --- | --- |
| `run_started` / `run_completed` / `run_failed` | Run 生命周期 + 预算快照 |
| `state_changed` | 状态机迁移（UI 的唯一状态来源） |
| `model_responded` | 模型、延迟、tokens、提议的 tool_calls |
| `tool_call_planned` | 模型提议了什么（含 args，原样记录） |
| `tool_rejected` | 为什么拒绝：`INVALID_ARGS` / `UNKNOWN_TOOL` / `DUPLICATE_CALL` /（M2）`POLICY_DENIED` |
| `tool_result` | 执行结果 / `TIMEOUT` / 网关错误码 |
| `answer` | 最终回答 |
| `budget_exceeded` | 熔断原因与用量 |

一个 `EventStream` 扇出到多个 sink：`JsonlSink`（回放）、`ConsoleSink`（CLI）、`MemorySink`（测试）、（M6）`SSESink`。**演示、评测、单测看的是同一条链路。**

## 4. 工具契约

```python
ToolSpec(
    name, description,
    args_model,        # pydantic，extra="forbid"
    handler,           # (args, gateway) -> dict
    risk,              # L0/L1/L2/L3
    side_effect, idempotent, timeout_s, scopes,
)
```

- **Schema 与校验同源**：`args_model` 同时生成 OpenAI function schema 和运行时校验，杜绝「文档说 16–30、代码不校验」。
- **`extra="forbid"`**：模型多编一个字段必须报错，不能被静默丢弃。
- **`risk`/`side_effect`/`idempotent` 是运行时输入**，不是注释：M2 用它做门控，M4 用它决定能否自动重试。

风险分级：

| 等级 | 含义 | 处理 |
| --- | --- | --- |
| L0 | 只读（车况、POI 检索） | 直接执行 |
| L1 | 舒适性（温度、风量、媒体） | 直接执行，写审计 |
| L2 | 安全相关（车窗、门锁） | 车况门控 + 二次确认 |
| L3 | 语音不执行（如行驶中开门） | 直接拒绝 + 解释原因 |

## 5. 预算与熔断

| 预算 | 默认 | 位置 |
| --- | --- | --- |
| `max_steps` | 12 | 每次模型调用前 `start_step()`（超限不计数、直接抛） |
| `max_tokens` | 32000 | 每轮 usage 累加后 `check()` |
| `wall_clock_s` | 60 | 每轮 `check()` |
| `tool_timeout_s` | 5 | `asyncio.wait_for` 包裹单次工具执行 |

超预算 → `budget_exceeded` + `FAILED`，不是让模型「再试一次」。

## 6. 端云协同（M8）

| 场景 | 路由 | 理由 |
| --- | --- | --- |
| 「空调 24 度」 | 本地 | 简单、低延迟、离线可用 |
| 「导航去虹桥，找沿途快充」 | 云端 | 多步规划、POI 检索 |
| 断网 + 搜附近 | 拒绝/降级 | 不假装能查 |

接口不变，只换 `LLMClient` 实现；`provider=mock` 永远是最后的安全网。

## 7. 关键取舍

| 决定 | 理由 | 代价 / 怎么讲 |
| --- | --- | --- |
| 手写 Runtime，不用 LangGraph | 要能讲清 loop/状态/幂等/恢复的每一层 | 少了很多现成能力；但 LangGraph 的 State/Checkpointer/Interrupt 与本项目一一对应，可以迁移 |
| Python Runtime + C++ 网关 | 决策层迭代快；车控边界必须真实（状态化、实时、安全） | 多一层进程/协议；换来「Agent 的最后一公里」可信度 |
| SQLite | 单机、事务、可 `sqlite3` 直接检查 | 不适合横向扩展（Demo 也不需要） |
| pydantic 做 Schema | 校验与文档同源 | 依赖 pydantic；比手写 jsonschema 少一半代码 |
| mock 优先 | 单测/评测必须确定性；演示要能离线 | mock 的能力 ≠ 真实模型能力，评测数字分开报 |

## 8. 路线图上的设计位

- **M1 上下文**：分层（system > 任务状态 > 工具 schema > 最近 6 轮 > 工具结果摘要 > 记忆 > RAG > 早期摘要）+ 预算 + 压缩；工具原始结果外置 artifact。
- **M2 策略**：`Decision(allow | need_confirm | reject)`；确认后**重跑 policy** 再执行（车况可能变了）。
- **M4 持久化**：`tasks / runs / events / tool_calls / checkpoints`；`tool_calls.idempotency_key` 唯一索引兼作结果日志，执行顺序 `intent → execute → result → checkpoint`。
- **M5 评测**：YAML 场景（初始车况、多轮输入、期望终态、禁止工具、必须包含文本）+ 失败分类（`WRONG_TOOL`/`WRONG_ARGS`/`UNDER_BLOCK`/`RECOVERY_DUP`/...）。
