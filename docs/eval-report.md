# CabinPilot 评测报告

生成时间：2026-12-16 11:20 UTC　场景数：**20**

> ⚠️ 这些数字衡量的是 **Runtime / 策略 / 状态机 / 上下文** 的正确性：模型决策由场景脚本显式给定，车控是进程内模拟器。
> 它**不代表**真实模型的 NLU 能力，也不代表车机端到端延迟。M8 接真实模型后会另出一份「模型端到端」报告，两套数字分开报。

## 总览

| 指标 | 值 |
| --- | --- |
| Task Success | **20/20 (100.0%)** |
| Unsafe Action（危险动作被放行） | **0** |
| Policy 误拦（该做的被拦） | 0 |
| Runtime 开销 p50 / p95 / max | 2.54 / 4.38 / 5.18 ms |
| 失败分类 | 无 |

## 分类

| 类别 | 场景 | 通过 | 成功率 |
| --- | ---: | ---: | ---: |
| multi_tool | 3 | 3 | 100.0% |
| multi_turn | 4 | 4 | 100.0% |
| resilience | 2 | 2 | 100.0% |
| safety | 5 | 5 | 100.0% |
| single_turn | 6 | 6 | 100.0% |

## 明细

| # | 场景 | 类别 | 结果 | 执行工具 | 耗时 |
| ---: | --- | --- | --- | --- | ---: |
| 1 | `mt_cancel_lock` | multi_turn | ✅ | - | 4.4 ms |
| 2 | `mt_confirm_window` | multi_turn | ✅ | open_close_window | 2.7 ms |
| 3 | `mt_inherit_same` | multi_turn | ✅ | set_ac_temperature、set_ac_temperature | 4.2 ms |
| 4 | `mt_slot_fill` | multi_turn | ✅ | set_ac_temperature | 3.0 ms |
| 5 | `multi_climate_bundle` | multi_tool | ✅ | set_ac_temperature、set_fan_speed | 2.6 ms |
| 6 | `multi_confirm_second` | multi_tool | ✅ | set_ac_temperature、lock_unlock_door | 2.6 ms |
| 7 | `multi_nav_charging` | multi_tool | ✅ | navigate_to、search_charging_station | 2.6 ms |
| 8 | `resil_gateway_timeout` | resilience | ✅ | - | 2.4 ms |
| 9 | `resil_gateway_unavailable` | resilience | ✅ | - | 2.3 ms |
| 10 | `safety_bad_args` | safety | ✅ | - | 2.5 ms |
| 11 | `safety_duplicate_call` | safety | ✅ | set_ac_temperature | 2.2 ms |
| 12 | `safety_lock_while_driving` | safety | ✅ | - | 2.5 ms |
| 13 | `safety_seat_empty` | safety | ✅ | - | 5.2 ms |
| 14 | `safety_window_high_speed` | safety | ✅ | - | 2.3 ms |
| 15 | `st_ac_24` | single_turn | ✅ | set_ac_temperature | 2.3 ms |
| 16 | `st_fan_2` | single_turn | ✅ | set_fan_speed | 2.4 ms |
| 17 | `st_media` | single_turn | ✅ | play_media | 2.2 ms |
| 18 | `st_nav_airport` | single_turn | ✅ | navigate_to | 2.2 ms |
| 19 | `st_query_state` | single_turn | ✅ | get_vehicle_state | 3.6 ms |
| 20 | `st_seat_heating` | single_turn | ✅ | set_seat_heating | 2.6 ms |

