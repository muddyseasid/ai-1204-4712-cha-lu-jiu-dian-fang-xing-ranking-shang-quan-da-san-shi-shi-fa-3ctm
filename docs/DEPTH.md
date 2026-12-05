# 差旅酒店房型精排与商圈打散实时房态重排引擎 — 工程深度登记

- 项目：差旅酒店房型精排与商圈打散实时房态重排引擎（`hotel_offer_rank`）
- 领域：AI/ML - 搜索与推荐
- 子方向：精排重排与多样性-时效约束
- 规模：精简
- 运行形态：纯后端 CLI + HTTP API（Python 3.11 纯标准库 + SQLite WAL）

## 功能模块

| 编号 | 模块名称 | 核心职责 | 核心文件 | 独立测试 |
|---|---|---|---|---|
| M1 | 商旅行程与历史特征归一化（`itinerary_norm`） | 解析半开入住离店日期窗 `[check_in, check_out)`、匹配职级差标上限、执行严格 Point-in-Time 历史订房特征回溯 | `src/hotel_offer_rank/itinerary_norm/contracts.py`, `src/hotel_offer_rank/itinerary_norm/stay_window.py`, `src/hotel_offer_rank/itinerary_norm/service.py` | `tests/test_itinerary_norm.py` |
| M2 | 实时房态衰减与价位标准化（`rate_freshness`） | 校验库存、报价 TTL 时效衰减与半开有效期覆盖，使用 Welford 在线算法稳健计算价位 Z-score（大偏移量与零方差保护） | `src/hotel_offer_rank/rate_freshness/contracts.py`, `src/hotel_offer_rank/rate_freshness/quote_decay.py`, `src/hotel_offer_rank/rate_freshness/service.py` | `tests/test_rate_freshness.py` |
| M3 | 订房转化精排与多路融合（`booking_scorer`） | 基于首屏曝光位置倾向（IPS）去除展示位置偏置，采用尺度不变 RRF 融合多因子异构得分并确保批查询严格不变性 | `src/hotel_offer_rank/booking_scorer/contracts.py`, `src/hotel_offer_rank/booking_scorer/rank_fusion.py`, `src/hotel_offer_rank/booking_scorer/service.py` | `tests/test_booking_scorer.py` |
| M4 | 转化率校准与异常拒推（`calibration_head`） | 对原始订房 logit 执行温度缩放校准以降低 ECE，对极端高价或未知房型触发显式 OOD 拒推标记 | `src/hotel_offer_rank/calibration_head/contracts.py`, `src/hotel_offer_rank/calibration_head/temp_calibrator.py`, `src/hotel_offer_rank/calibration_head/service.py` | `tests/test_calibration_head.py` |
| M5 | 商圈集团滑窗多样性打散（`district_spread`） | 基于滑窗 MMR 重排与高佣金同集团抑制，平衡相关度与商圈/连锁集团覆盖，稀疏库存时优雅降级放宽约束 | `src/hotel_offer_rank/district_spread/contracts.py`, `src/hotel_offer_rank/district_spread/mmr_shuffler.py`, `src/hotel_offer_rank/district_spread/service.py` | `tests/test_district_spread.py` |
| M6 | 差旅规则仲裁与坑位分配（`policy_capper`） | 对禁订、协议价、职级差标与软提示规则执行显式优先级裁决（规则顺序无关），并用最大余额法精确守恒切分价位档坑位 | `src/hotel_offer_rank/policy_capper/contracts.py`, `src/hotel_offer_rank/policy_capper/cap_arbitrator.py`, `src/hotel_offer_rank/policy_capper/service.py` | `tests/test_policy_capper.py` |
| M7 | 策略版本追踪与房态对账（`stay_reconciler`） | 核验坑位配额守恒、OOD/过期/禁订零泄漏，计算相对上一回执的策略版本与房态修订差异，并将 SHA-256 对账回执写入 SQLite WAL | `src/hotel_offer_rank/stay_reconciler/contracts.py`, `src/hotel_offer_rank/stay_reconciler/audit_verifier.py`, `src/hotel_offer_rank/stay_reconciler/service.py` | `tests/test_stay_reconciler.py` |

## 陷阱登记

| 编号 | 陷阱名称 | 工程处理说明 | 处理位置 | 测试 |
|---|---|---|---|---|
| TRAP-19 | 多规则冲突显式优先级裁决（顺序无关） | 命中同一房型的禁订、协议价白名单、职级差标、优选集团与商圈提醒规则统一按 `(-priority, action_precedence, rule_id)` 规范排序，任意重排输入规则顺序不改变最终裁决结果 | `src/hotel_offer_rank/policy_capper/cap_arbitrator.py` | `tests/test_policy_capper.py::TestPolicyCapper::test_conflicting_rules_explicit_priority_order_invariant` |
| TRAP-23 | 半开日期区间 `[start, end)` 不重不漏 | 入住离店区间拆分为半开夜间 `[d, d+1)`，相邻行程首尾相接无重叠；报价有效期 `[valid_from, valid_until)` 需完整覆盖每一入住夜 | `src/hotel_offer_rank/itinerary_norm/stay_window.py`, `src/hotel_offer_rank/rate_freshness/quote_decay.py` | `tests/test_itinerary_norm.py::TestItineraryNorm::test_half_open_stay_nights_adjacent_no_overlap` |
| TRAP-24 | 价位档坑位最大余额法精确守恒 | 经济/舒适/高端价位档配额采用 `fractions.Fraction` 精确计算商与余数并按最大余额法（Hamilton）补齐，确保总坑位严格等于请求值 | `src/hotel_offer_rank/policy_capper/cap_arbitrator.py` | `tests/test_policy_capper.py::TestPolicyCapper::test_largest_remainder_exact_slot_conservation_equal_thirds` |
| TRAP-32 | Welford 稳健标准化与零方差保护 | 采用单遍 Welford 递推计算均值与方差，避免大偏移量下 `E[x^2]-E[x]^2` 灾难性抵消；当方差近似为零时显式返回 `z=0.0` 并标记 `zero_variance_guarded` | `src/hotel_offer_rank/rate_freshness/quote_decay.py` | `tests/test_rate_freshness.py::TestRateFreshness::test_welford_large_offset_avoids_catastrophic_cancellation` |
| TRAP-42 | 历史订房特征严格 Point-in-Time 回溯 | 聚合商旅历史转化率、均价与复住次数时严格截断 `booked_at <= request_ts`，修改或追加未来日志绝不污染当前请求特征 | `src/hotel_offer_rank/itinerary_norm/stay_window.py` | `tests/test_itinerary_norm.py::TestItineraryNorm::test_mutating_future_booking_logs_does_not_change_features` |
| TRAP-44 | 温度缩放降低 ECE 与 OOD 显式拒推 | 通过黄金分割优化正标量温度 `T` 最小化验证集 NLL 以降低校准误差 ECE；对未知房型、极端房价偏差与越界 logit 触发显式 `ood_rejected=True` 拒推 | `src/hotel_offer_rank/calibration_head/temp_calibrator.py` | `tests/test_calibration_head.py::TestCalibrationHead::test_temperature_scaling_reduces_ece_on_overconfident_logits` |
| TRAP-50 | IPS 位置去偏与异构分数 RRF 融合 | 使用截断位置倾向 `p(pos)` 进行自归一化 IPS 转化估计消除首屏曝光偏置；多因子异构通道采用秩倒数融合（RRF），单路乘性缩放不改变融合分数与排序 | `src/hotel_offer_rank/booking_scorer/rank_fusion.py` | `tests/test_booking_scorer.py::TestBookingScorer::test_rrf_fusion_invariant_to_single_channel_rescaling` |
| TRAP-53 | 单条与批量搜索严格批不变性 | `score_single` 与 `score_batch` 完全隔离请求上下文，无跨请求共享统计或批归一化泄漏，拼批规模与顺序变化不改变任意请求的得分与排序 | `src/hotel_offer_rank/booking_scorer/rank_fusion.py` | `tests/test_booking_scorer.py::TestBookingScorer::test_batch_scoring_exact_invariance_vs_single_query` |
| TRAP-57 | 乱序晚到房态按观测事件时间守单调，补录价格不整包丢弃 | 入库追加不可变审计行；每 `offer_id` 的有效房态按 `(observed_at 事件时间, snapshot_id)` 取最新，晚到旧包标记 `late_state_suppressed` 不得回退库存（旧包不能复活最新满房）；显式 `price_backfill/backfill_price` 等补录价格写入 `rate_price_backfills` 并叠加到有效快照价，M2 批内重复包走同一裁决 | `src/hotel_offer_rank/core/rate_monotonic.py`, `src/hotel_offer_rank/core/stay_ledger.py`, `src/hotel_offer_rank/rate_freshness/monotonic.py` | `tests/test_late_rate_room_coldstart.py::TestEventTimeMonotonicRateIngestion` |
| TRAP-58 | IPS 去偏转化细化至酒店+房型并分层收缩 | SNIPS 按 `(hotel_id, room_type)` 聚合，房型单元格以房型先验强度向酒店级 IPS 收缩、酒店级再向查询先验收缩；无房型观测回退酒店级、再回退查询先验，避免同酒店高转化房型掩盖低转化房型 | `src/hotel_offer_rank/booking_scorer/rank_fusion.py` | `tests/test_late_rate_room_coldstart.py::TestRoomTypeGranularIPS` |
| TRAP-59 | 新签零单协议酒店冷启探索且不误伤长尾 | 仅当携带新签信号（offer 标记/签约时间窗/策略新签规则）且全量 PIT 订单中该酒店零单时，施加有界确定性 UCB 探索加成、独立 RRF 探索通道（权重 0.18 并等比让渡四路权重）与 M6 有限 BOOST；无协议信号的普通零单酒店不触发 | `src/hotel_offer_rank/booking_scorer/rank_fusion.py`, `src/hotel_offer_rank/cli.py` | `tests/test_late_rate_room_coldstart.py::TestNewAgreementColdStartExploration` |

## 持久化与跨模块版本传播

`src/hotel_offer_rank/core/stay_ledger.py` 使用 SQLite WAL 模式持久化 6 张核心表：

1. `policy_versions`：企业差旅策略版本、城市等级与职级差标上限、价位档权重
2. `policy_rules`：附带显式优先级的禁订、协议价、差标与提示规则（含 `newly_signed/signed_at` 新签冷启信号列）
3. `rate_inventory`：带 `revision` 版本号的实时房态库存与报价时间戳快照（追加审计行；含协议标记与补录标记列）
4. `rate_price_backfills`：乱序晚到报价中携带的补录价格台账，保证价格补充不随旧房态裁决被丢弃
5. `booking_history`：用于 Point-in-Time 特征回溯与 IPS 曝光位置去偏的历史订房日志
6. `reconciliation_receipts`：包含策略版本、房态修订号、配额守恒标记与 SHA-256 摘要的对账回执

有效房态读取（`list_latest_rate_snapshots` / `resolve_monotonic_rate_state`）不再按最后写入 `MAX(snapshot_id)` 取胜，而是按观测事件时间 `observed_at` 单调裁决；旧库缺列时 `_migrate_schema_columns` 自动 `ALTER TABLE` 补齐。

当调用 `update-rates` 或 `POST /api/rates/update` 更新房态库存，或调用 `update-policy` / `POST /api/policy/update` 发布新策略版本时，变更经 SQLite WAL 持久化并按 `rate_freshness -> booking_scorer -> policy_capper -> stay_reconciler` 链路自动生效，对账回执会显式记录版本跃迁与上下榜房型差异。
