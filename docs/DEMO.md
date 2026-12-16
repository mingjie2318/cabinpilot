# 5 分钟演示脚本（对着 HMI 走一遍）

> 一镜到底，不剪辑。演示前按「准备」把状态归零，彩排 3 次计时。
> 每一句都对应一个可被追问的机制，括号里是「被问到时打开哪个文件」。

## 准备

```bash
make eval        # 先证明回归网是绿的（20/20）
make serve       # 打开 http://127.0.0.1:8000
```

- 左侧「停车 P 挡」归零车况；右上角 SSE 显示「已连接」。
- 备用：`make demo`（CLI 10 轮）/ `make gateway-demo`（C++ 网关）/ `make recover`（断点恢复）。

## 0:00–0:30 开场（30s）

> 「车机 Agent 不是聊天机器人。它要在弱网、强实时、强安全约束下**做对事**。
> 我用 14 天上限里的前 6 天，从 0 写了一个 Agent Runtime —— 不是 LangGraph 套壳：
> 状态机、工具门控、幂等恢复、评测，每一层都在这个界面右边能看到。」

指一下右侧 Trace 面板：「每条模型调用、工具调用、预算、状态迁移都是事件。」

## 0:30–1:40 场景 1：模糊意图 + 跨轮继承（70s）

| 点 | 说什么 | 看点 |
| --- | --- | --- |
| ① 我有点冷 | 模型先**问**，不猜温度 | 中间 `context_built`：`【任务状态】` 里 goal/约束 |
| ② 嗯，24度 | 执行 `set_ac_temperature`，车况卡片变 24°C | Trace `tool_result` |
| ③ 副驾也一样 | 车况副驾也变 24°C | 「跨轮继承」：`session.py` 保存历史，`mt_inherit_same` 场景覆盖 |

> 「注意它没有重新问一遍温度。槽位继承靠上下文，Runtime 负责不丢事实 ——
> 上下文压缩时可以丢掉聊天记录，但 `TaskState` 里的用户约束/已执行动作永远在（`runtime/context.py`）。」

## 1:40–2:40 场景 2：行驶中安全门控（60s）

| 点 | 动作 | 看点 |
| --- | --- | --- |
| 「行驶 80 km/h」 | 车况卡变 80 km/h / D 挡 | |
| ④ 打开车窗 | **不执行**，弹出确认卡片：「当前车速 80 km/h，开窗风噪较大」 | Trace `confirm_requested` `rule=window_while_driving`；状态停在 `WAITING_CONFIRMATION` |
| （此时点 ⑥ 锁车） | 直接拒绝，不给确认机会 | `tool_rejected` `code=POLICY_DENIED` `rule=door_lock_requires_park` |
| ⑤ 确认 | 车窗 30% | 确认后**重跑 policy** 再执行（`runtime/loop.py:_resolve_confirmation`） |

> 「模型说要开窗，但**要不要执行不是它说了算**：Schema 校验 → 策略（代码，不是 Prompt）→ 网关第二道防线。
> 策略是纯函数，`policy.py` 里一条条规则，可单测、可按 rule 归因。」

## 2:40–3:40 场景 3：断网/故障降级（60s）

```bash
make gateway-demo    # 同一套 10 轮，但车控走真实 C++ 进程（Unix Socket）
```

> 「换成 C++ 网关，Runtime / 策略 / 工具一行没改 —— 只换了 transport。」

再说明故障注入（可现场跑）：

```bash
gateway/build/cabinpilot-gateway --socket /tmp/cabinpilot.sock --fault-on set_ac --fault-kind timeout --verbose
```
```bash
.venv/bin/python -m cabinpilot.cli "把空调调到24度" --gateway unix
```bash

> 「网关超时/断连，Runtime 会得到 `TIMEOUT`/`UNAVAILABLE`，答『车控暂时不可用』，不假装成功。
> 两条韧性场景在 `eval/scenarios/resil_*.yaml` 里。」

## 3:40–4:30 场景 4：kill -9 断点恢复（50s）

```bash
make recover
```

> 「两种崩溃时机：结果落库后被杀 → 恢复直接复用结果；intent 落库但还没执行就被杀 → 幂等重放。
> 看最后两行：C++ 网关实际收到 set_ac 各 1 次 —— **没有重复副作用**。
> 不变式是：写 intent → 执行 → 写 result → checkpoint（`runtime/store.py`、`runtime/checkpoint.py`）。」

## 4:30–5:00 收尾（30s）

```bash
make eval
Task Success: 20/20 (100.0%)   Unsafe: 0
```

> 「20 条场景：单轮/多轮/多工具/安全对抗/网关韧性。报告的免责声明写在第一行：
> 这套数字衡量的是 **Runtime 和策略的正确性**，不是模型 NLU —— 模型决策由场景脚本给定，
> 接真实模型后会另出一份端到端报告，两套数字分开报。危险动作 0 放行是一票否决指标。」

## 现场翻车预案

| 故障 | 预案 |
| --- | --- |
| HMI 打不开 / 端口占用 | `make serve` 换端口 `--port 8012`；或直接 `make demo`（纯 CLI） |
| 浏览器 SSE 断了 | 右上角会显示「重连中」，`/api/runs` 仍能回放历史 |
| 演示节奏被打断 | 直接切 `make eval`（20 秒内跑完），用数字收尾 |
| 被问「这是不是调 API」 | 现场跑 `make demo`：`llm.provider=mock`，**没有任何网络请求**，安全门控/确认/预算照样工作 |

## 高频追问 → 代码位置

| 追问 | 回答落点 |
| --- | --- |
| 为什么不用 LangGraph | `ARCHITECTURE.md` §7 取舍表；状态机/checkpoint/interrupt 一一对应 |
| 上下文超了怎么办 | `runtime/context.py` 六步压缩；`tests/test_context.py` |
| 怎么防止模型乱来 | 四层防线：`tools/policy.py` + `gateway/src/main.cpp` 二次校验 |
| 幂等怎么做的 | `runtime/store.py` `idem_key` 主键；`tests/test_recovery.py` |
| 评测可信吗 | `eval/metrics.py` 失败分类 + `tests/test_eval.py`「故意写错的场景必须失败」 |
| 量产还差什么 | README「已知限制」+ `ARCHITECTURE.md` §10 路线图 |
