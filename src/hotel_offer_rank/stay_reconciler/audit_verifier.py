"""Audit verifier for quota conservation, leak prevention, and real-time state change diffs."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from hotel_offer_rank.calibration_head.contracts import CalibrationBatch
from hotel_offer_rank.core.stay_ledger import ReconciliationRow
from hotel_offer_rank.itinerary_norm.contracts import NormalizedItinerary
from hotel_offer_rank.policy_capper.contracts import PolicyCappingResult
from hotel_offer_rank.rate_freshness.contracts import RateFreshnessBatch
from hotel_offer_rank.stay_reconciler.contracts import (
    ReconciliationDiff,
    ReconciliationFinding,
    ReconciliationReceipt,
)


def compute_reconciliation_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_state_change_diff(
    previous: ReconciliationRow | None,
    current_policy_version: str,
    current_rate_revision: int,
    current_offer_ids: list[str],
) -> ReconciliationDiff:
    if previous is None:
        return ReconciliationDiff(
            has_previous=False,
            previous_receipt_id=None,
            previous_policy_version=None,
            current_policy_version=current_policy_version,
            policy_version_changed=False,
            previous_rate_revision=None,
            current_rate_revision=current_rate_revision,
            rate_revision_changed=False,
            added_offer_ids=tuple(current_offer_ids),
            removed_offer_ids=(),
            order_changed=False,
        )

    prev_ids = list(previous.payload.get("allocated_offer_ids", []))
    prev_set = set(prev_ids)
    curr_set = set(current_offer_ids)
    added = tuple(oid for oid in current_offer_ids if oid not in prev_set)
    removed = tuple(oid for oid in prev_ids if oid not in curr_set)
    order_changed = prev_ids != current_offer_ids

    return ReconciliationDiff(
        has_previous=True,
        previous_receipt_id=previous.receipt_id,
        previous_policy_version=previous.policy_version,
        current_policy_version=current_policy_version,
        policy_version_changed=previous.policy_version != current_policy_version,
        previous_rate_revision=previous.rate_revision,
        current_rate_revision=current_rate_revision,
        rate_revision_changed=previous.rate_revision != current_rate_revision,
        added_offer_ids=added,
        removed_offer_ids=removed,
        order_changed=order_changed,
    )


def verify_and_build_receipt(
    itinerary: NormalizedItinerary,
    freshness_batch: RateFreshnessBatch,
    calibration_batch: CalibrationBatch,
    policy_result: PolicyCappingResult,
    previous_receipt: ReconciliationRow | None = None,
    recorded_at: str | None = None,
) -> ReconciliationReceipt:
    """Verify cross-module invariants and build an immutable reconciliation receipt."""
    findings: list[ReconciliationFinding] = []

    allocated_ids = [
        slot.diversified.calibrated.scored.candidate.offer.offer_id
        for slot in policy_result.allocated_slots
    ]
    allocated_set = set(allocated_ids)

    target_sum = sum(policy_result.target_tier_slots.values())
    quota_conserved = target_sum == policy_result.requested_total_slots
    if not quota_conserved:
        findings.append(
            ReconciliationFinding(
                code="QUOTA_NOT_CONSERVED",
                severity="ERROR",
                message=(
                    f"Target tier quota sum {target_sum} != requested_total_slots "
                    f"{policy_result.requested_total_slots}"
                ),
            )
        )

    if len(allocated_ids) > policy_result.requested_total_slots:
        findings.append(
            ReconciliationFinding(
                code="SLOT_OVERFLOW",
                severity="ERROR",
                message=f"Allocated {len(allocated_ids)} slots exceeds cap {policy_result.requested_total_slots}",
            )
        )

    if len(allocated_set) != len(allocated_ids):
        findings.append(
            ReconciliationFinding(
                code="DUPLICATE_OFFER_SLOT",
                severity="ERROR",
                message="Duplicate offer_id detected inside allocated recommendation slate",
            )
        )

    stale_ids = {drop.offer_id for drop in freshness_batch.dropped_offers}
    leaked_stale = sorted(allocated_set & stale_ids)
    if leaked_stale:
        findings.append(
            ReconciliationFinding(
                code="STALE_OFFER_LEAK",
                severity="ERROR",
                message=f"Stale or sold-out offers leaked into slate: {', '.join(leaked_stale)}",
            )
        )

    ood_ids = {
        item.scored.candidate.offer.offer_id
        for item in calibration_batch.ood_rejected_offers
    }
    leaked_ood = sorted(allocated_set & ood_ids)
    if leaked_ood:
        findings.append(
            ReconciliationFinding(
                code="OOD_OFFER_LEAK",
                severity="ERROR",
                message=f"OOD rejected offers leaked into slate: {', '.join(leaked_ood)}",
            )
        )

    blocked_ids = {dec.offer_id for dec in policy_result.blocked_decisions}
    leaked_blocked = sorted(allocated_set & blocked_ids)
    if leaked_blocked:
        findings.append(
            ReconciliationFinding(
                code="POLICY_BLOCKED_LEAK",
                severity="ERROR",
                message=f"Policy blocked offers leaked into slate: {', '.join(leaked_blocked)}",
            )
        )

    if not itinerary.diagnostic.valid_stay_window:
        findings.append(
            ReconciliationFinding(
                code="INVALID_STAY_WINDOW",
                severity="WARN",
                message="Stay window is invalid or non-positive; slate degraded safely",
            )
        )

    if itinerary.traveler_profile.future_records_excluded > 0:
        findings.append(
            ReconciliationFinding(
                code="PIT_FUTURE_LOGS_EXCLUDED",
                severity="INFO",
                message=(
                    f"Excluded {itinerary.traveler_profile.future_records_excluded} future booking records "
                    f"beyond request_ts {itinerary.request.request_ts}"
                ),
            )
        )

    late_suppressed = [
        e for e in freshness_batch.monotonic_events if e.action == "late_state_suppressed"
    ]
    if late_suppressed:
        suppressed_ids = sorted({e.offer_id for e in late_suppressed})
        findings.append(
            ReconciliationFinding(
                code="LATE_RATE_STATE_MONOTONIC",
                severity="INFO",
                message=(
                    f"按观测事件时间守单调性，抑制 {len(late_suppressed)} 条乱序晚到旧包的房态回退 "
                    f"（offer: {', '.join(suppressed_ids)}），最新满房/可售状态不被写入序覆盖"
                ),
            )
        )

    if freshness_batch.price_backfills:
        backfill_ids = sorted({b.offer_id for b in freshness_batch.price_backfills})
        findings.append(
            ReconciliationFinding(
                code="PRICE_BACKFILL_CAPTURED",
                severity="INFO",
                message=(
                    f"捕获 {len(freshness_batch.price_backfills)} 条迟到补录价格 "
                    f"（offer: {', '.join(backfill_ids)}），价格补充已合并而旧房态未回退"
                ),
            )
        )

    cold_explored = [
        item.scored.candidate.offer.offer_id
        for item in calibration_batch.eligible_offers
        if item.scored.cold_start_exploration
    ]
    if cold_explored:
        findings.append(
            ReconciliationFinding(
                code="COLD_START_EXPLORATION",
                severity="INFO",
                message=(
                    f"新签零单协议酒店触发冷启探索 {len(cold_explored)} 个房型报价: "
                    f"{', '.join(sorted(cold_explored))}"
                ),
            )
        )

    diff = build_state_change_diff(
        previous=previous_receipt,
        current_policy_version=policy_result.policy_version,
        current_rate_revision=freshness_batch.rate_revision,
        current_offer_ids=allocated_ids,
    )

    digest_body = {
        "request_id": itinerary.request.request_id,
        "itinerary_key": itinerary.itinerary_key,
        "policy_version": policy_result.policy_version,
        "rate_revision": freshness_batch.rate_revision,
        "requested_total_slots": policy_result.requested_total_slots,
        "target_tier_slots": policy_result.target_tier_slots,
        "actual_tier_slots": policy_result.actual_tier_slots,
        "allocated_offer_ids": allocated_ids,
        "stale_dropped_ids": sorted(stale_ids),
        "ood_rejected_ids": sorted(ood_ids),
        "policy_blocked_ids": sorted(blocked_ids),
    }
    digest = compute_reconciliation_digest(digest_body)
    ts = recorded_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    receipt_id = f"RCP-{itinerary.request.request_id}-{digest[:10]}"
    passed = not any(f.severity == "ERROR" for f in findings)

    return ReconciliationReceipt(
        receipt_id=receipt_id,
        request_id=itinerary.request.request_id,
        itinerary_key=itinerary.itinerary_key,
        policy_version=policy_result.policy_version,
        rate_revision=freshness_batch.rate_revision,
        requested_total_slots=policy_result.requested_total_slots,
        allocated_slot_count=len(allocated_ids),
        target_tier_slots=dict(policy_result.target_tier_slots),
        actual_tier_slots=dict(policy_result.actual_tier_slots),
        quota_conserved=quota_conserved,
        stale_dropped_count=len(freshness_batch.dropped_offers),
        ood_rejected_count=len(calibration_batch.ood_rejected_offers),
        policy_blocked_count=len(policy_result.blocked_decisions),
        passed_all_checks=passed,
        findings=tuple(findings),
        diff=diff,
        allocated_offer_ids=tuple(allocated_ids),
        digest=digest,
        recorded_at=ts,
        metadata={
            "future_bookings_excluded": itinerary.traveler_profile.future_records_excluded,
            "zero_variance_guarded": freshness_batch.rate_distribution.zero_variance_guarded,
            "temperature_used": calibration_batch.temperature_used,
            "late_state_suppressed": len(late_suppressed),
            "price_backfills_captured": len(freshness_batch.price_backfills),
            "cold_start_explored_offer_ids": sorted(cold_explored),
        },
    )
