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

- `RawRoomOffer`：酒店与房型标识、所属连锁集团 `chain_group`、商圈 `district`、价位档 `tier`、每晚报价 `nightly_rate`、实时可售房量 `available_rooms`、半开有效期 `[valid_from, valid_until)`、观测时间戳 `observed_at` 与 `quote_ttl_sec`
- `RateFreshnessBatch`：包含 `rate_revision`、有效候选 `fresh_candidates`（携带衰减后 `freshness_score` 与 Welford `rate_z_score`）、过滤明细 `dropped_offers` 以及 `WelfordRateDistribution`

### M3 `booking_scorer`

- `ScoredHotelOffer`：携带自归一化 IPS 去偏转化率 `ips_debiased_conv`、价位契合分 `rate_value_score`、行程相关分 `relevance_score`、各通道名次 `channel_ranks`、融合得分 `rrf_score` 以及待校准 `raw_booking_logit`
- `BookingScoreBatch`：保证单条请求与批处理请求的逐项分数与名次完全一致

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
