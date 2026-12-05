# 模块契约与接口规范（SPEC）

## 1. 流水线拓扑与依赖边界

本项目采用单向无环图（DAG）模块组织方式，跨模块调用严格限制为公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止直接导入其他模块的内部算法实现文件：

```text
core.stay_ledger (SQLite WAL 账本)
       ▲
       │
M1 itinerary_norm
       │ (NormalizedItinerary)
       ▼
M2 rate_freshness
       │ (RateFreshnessBatch)
       ▼
M3 booking_scorer
       │ (BookingScoreBatch)
       ▼
M4 calibration_head
       │ (CalibrationBatch)
       ▼
M5 district_spread
       │ (DistrictSpreadResult)
       ▼
M6 policy_capper
       │ (PolicyCappingResult)
       ▼
M7 stay_reconciler ──▶ SQLite WAL reconciliation_receipts
```

## 2. 核心数据契约

### M1 `itinerary_norm`

- `ItineraryRequest`：`request_id`, `traveler_id`, `employee_grade`, `city_code`, `city_tier`, `target_district`, `check_in`, `check_out`, `rooms_needed`, `requested_slots`, `request_ts`
- `NormalizedItinerary`：包含半开夜间列表 `night_spans`（长度 `nights_count`）、`grade_cap_cny`、严格 Point-in-Time 聚合后的 `TravelerHistoryProfile` 以及诊断状态 `ItineraryDiagnostic`

### M2 `rate_freshness`

- `RawRoomOffer`：酒店与房型标识、所属连锁集团 `chain_group`、商圈 `district`、价位档 `tier`、每晚报价 `nightly_rate`、实时可售房量 `available_rooms`、半开有效期 `[valid_from, valid_until)`、观测时间戳 `observed_at` 与 `quote_ttl_sec`；另携带乱序补录标记 `price_backfill/backfill_price` 与新签协议标记 `new_agreement/agreement_status/agreement_signed_at`（均为可选）
- `RateFreshnessBatch`：包含 `rate_revision`、有效候选 `fresh_candidates`（携带衰减后 `freshness_score` 与 Welford `rate_z_score`）、过滤明细 `dropped_offers`、`WelfordRateDistribution`，以及事件时间单调裁决明细 `monotonic_events`（`late_state_suppressed` / `price_backfill_merged` 等）与 `price_backfills` 补录价格台账
- 房态单调性：同一 `offer_id` 的有效状态按 `(observed_at, snapshot_id)` 取事件最新行；晚到旧包只留审计与价格补充，不得回退库存（旧包不可复活最新满房）

### M3 `booking_scorer`

- `ScoredHotelOffer`：携带自归一化 IPS 去偏转化率 `ips_debiased_conv`（房型粒度，等于 `room_type_ips_conv`）、酒店级回退值 `hotel_ips_conv` 与 `conversion_granularity`、价位契合分 `rate_value_score`、行程相关分 `relevance_score`、各通道名次 `channel_ranks`（含 `cold_start_exploration` 通道）、融合得分 `rrf_score`、待校准 `raw_booking_logit`，以及冷启字段 `cold_start_exploration/exploration_bonus/exploration_signal`
- `BookingScoreBatch`：保证单条请求与批处理请求的逐项分数与名次完全一致；另携带 `ips_hotel_rates`（酒店级）、`ips_room_type_rates`（`hotel_id::room_type` 键的房型级分层收缩率）与 `cold_start_offer_ids/cold_start_hotel_ids`
- 新签零单协议酒店（offer 标记 / 策略新签规则 / 签约时间窗认定，且 PIT 订单中该酒店零单）获得有界 UCB 探索加成与独立 RRF 探索通道 + M6 有限 BOOST；无协议信号的普通零单酒店不触发

### M4 `calibration_head`

- `CalibratedOffer`：`uncalibrated_prob`、`calibrated_prob`、`temperature_used`、`ood_rejected`、`ood_reasons`
- `CalibrationBatch`：显式分离 `eligible_offers` 与 `ood_rejected_offers`，并可携带温度拟合报告 `CalibrationFitReport`（含校准前后 ECE 与 NLL）

### M5 `district_spread`

- `DiversifiedOffer`：`rank_position`、`mmr_score`、`window_max_similarity`、`diversity_relaxed`
- `DiversityMetrics`：`distinct_chains`、`distinct_districts`、`chain_coverage_ratio`、`district_entropy`、`max_consecutive_chain`、`relaxed_slots`

### M6 `policy_capper`

- `TravelPolicyRule`：`rule_id`, `rule_type`, `scope_type`, `scope_value`, `action`, `priority`, `cap_override`, `reason`
- `RuleDecision`：`allowed`, `verdict`, `winning_rule_id`, `winning_priority`, `effective_cap_cny`, `matched_rule_ids`, `advisories`, `boost_applied`
- `PolicyCappingResult`：`policy_version`, `requested_total_slots`, `target_tier_slots`（严格满足总和守恒）, `actual_tier_slots`, `allocated_slots`, `blocked_decisions`

### M7 `stay_reconciler`

- `ReconciliationReceipt`：`receipt_id`, `policy_version`, `rate_revision`, `quota_conserved`, `passed_all_checks`, `findings`, `diff`（与历史回执的版本与上下榜对比）, `digest`（SHA-256 校验摘要）

## 3. HTTP API 规范

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 返回服务健康状态与 SQLite WAL 账本当前策略版本、房态修订号 |
| `GET` | `/routes` | 返回全部已注册路由列表 |
| `GET` | `/api/policy/active` | 返回当前生效策略版本与全部规则 |
| `POST` | `/api/policy/update` | 发布新版本企业差旅策略并设为生效状态 |
| `POST` | `/api/rates/update` | 批量写入实时房态/房价快照并递增 `rate_revision` |
| `POST` | `/api/rank` | 支持单条 `{"request": ...}` 或批量 `{"requests": [...]}` 精排与对账 |
| `GET` | `/api/reconcile/receipts` | 按时间倒序查询持久化对账回执（支持 `limit` 参数） |

## 4. 退化与异常兜底策略

1. **非正入住窗**：`check_out <= check_in` 时标记 `valid_stay_window=False`，下游不推荐任何不合法房型并输出可读对账告警。
2. **未来日志混入**：`booked_at > request_ts` 的订房记录在特征提取前彻底过滤，并计入 `future_records_excluded`。
3. **全同价零方差**：Welford 标准差 `<= 1e-12` 时返回 `rate_z_score=0.0` 与 `zero_variance_guarded=True`，杜绝除零与 `NaN`。
4. **OOD 异常报价与未知房型**：在校准层显式标记 `ood_rejected=True` 并移出候选池，确保不进入最终推荐坑位。
5. **稀疏同集团库存**：滑窗 MMR 在无可选异集团候选时自动放宽窗口硬上限并记录 `diversity_relaxed=True`，避免错误丢弃合法合规房型。
6. **乱序晚到房态**：入库与批内归并均以观测事件时间 `observed_at` 守单调性，写入序（`snapshot_id`）仅作同事件时间的确定性 tie-break；晚到旧包不能把更新的满房状态挤回可售。含补录价格的迟到报价不整包拒收：价格写入 `rate_price_backfills` 并叠加到有效快照，对账产出 `LATE_RATE_STATE_MONOTONIC` / `PRICE_BACKFILL_CAPTURED` 审计发现。
7. **房型粒度去偏**：IPS 转化按酒店+房型聚合与分层收缩，房型样本稀疏时回退酒店级/查询先验，杜绝同酒店高转化房型掩盖低转化房型。
8. **新签零单酒店冷启**：对认定为新签协议且全历史零单的酒店施加有界探索（确定性 UCB 加成 + RRF 探索通道 + 坑位选择有限 BOOST），使其在稀缺坑位下获得公平曝光；治理类规则（DENY/超标/OOD/过期/满房）仍优先拦截，探索不绕过任何合规裁决。
