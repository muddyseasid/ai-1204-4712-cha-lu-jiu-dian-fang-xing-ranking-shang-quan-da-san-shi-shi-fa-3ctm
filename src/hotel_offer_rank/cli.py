"""CLI orchestration and subcommands for corporate travel hotel offer ranking."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterable

from hotel_offer_rank.booking_scorer import BookingScorerService
from hotel_offer_rank.calibration_head import CalibrationConfig, CalibrationHeadService
from hotel_offer_rank.core.rate_monotonic import parse_event_timestamp_or_min
from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.district_spread import DistrictSpreadService, SpreadConfig
from hotel_offer_rank.itinerary_norm import (
    BookingRecord,
    ItineraryNormService,
    ItineraryRequest,
)
from hotel_offer_rank.policy_capper import PolicyCapperService, TravelPolicyRule
from hotel_offer_rank.rate_freshness import RateFreshnessService, RawRoomOffer
from hotel_offer_rank.stay_reconciler import StayReconcilerService


def default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_policy_path() -> Path:
    return default_project_root() / "configs" / "travel_policy.json"


def default_sample_path(filename: str) -> Path:
    return default_project_root() / "sample_data" / filename


def load_json_file(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


#: 仅这些规则类型本身即表示“新签/入驻”（普通 contract_whitelist 是存量协议，
#: 需配合新签标记、签约时间窗或中文“新签”理由才认定为冷启对象）。
NEW_AGREEMENT_RULE_TYPES = frozenset(
    {"new_agreement", "new_contract", "agreement_onboarding", "new_partner"}
)
NEW_AGREEMENT_REASON_KEYWORDS = ("新签", "新签约", "新签协议", "新协议", "新合作", "newly signed", "new agreement")
COLD_START_RULE_PRIORITY = 35


def coerce_cold_start_hotel_ids(*values: Any) -> list[str]:
    """Normalize cold-start hotel id lists coming from request/payload/kwargs."""
    ids: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            candidates = [value]
        elif isinstance(value, (list, tuple, set)):
            candidates = [str(item) for item in value]
        else:
            continue
        for hotel_id in candidates:
            hid = str(hotel_id).strip()
            if hid and hid not in seen:
                seen.add(hid)
                ids.append(hid)
    return ids


def derive_new_agreement_hotel_ids(
    rules: Iterable[TravelPolicyRule] | None,
    request_ts: str | None = None,
    window_days: int = 180,
) -> list[str]:
    """Derive newly signed agreement hotel ids from policy rules.

    Recognition: hotel-scoped rules carrying an explicit new flag, a dedicated
    new-agreement rule type, a signing timestamp inside the cold-start window,
    or Chinese reason text mentioning a newly signed agreement. Generic
    ``contract_whitelist`` rules for incumbent agreements are excluded unless
    they carry one of these new-signals.
    """
    ids: list[str] = []
    seen: set[str] = set()
    for rule in rules or ():
        if (rule.scope_type or "").lower() != "hotel_id":
            continue
        rule_type = (rule.rule_type or "").lower()
        reason = (rule.reason or "").lower()
        is_new = (
            bool(rule.newly_signed)
            or rule_type in NEW_AGREEMENT_RULE_TYPES
            or any(keyword.lower() in reason for keyword in NEW_AGREEMENT_REASON_KEYWORDS)
        )
        if not is_new and rule.signed_at and request_ts:
            try:
                age = parse_event_timestamp_or_min(request_ts) - parse_event_timestamp_or_min(rule.signed_at)
                if timedelta(0) <= age <= timedelta(days=max(0, int(window_days))):
                    is_new = True
            except (TypeError, ValueError):
                is_new = False
        if is_new and rule.scope_value and rule.scope_value not in seen:
            seen.add(rule.scope_value)
            ids.append(rule.scope_value)
    return ids


def _load_effective_rules(ledger: StayLedger | None) -> list[TravelPolicyRule]:
    if ledger is None:
        return []
    active = ledger.get_active_policy()
    if active is None:
        return []
    _version_row, rule_rows = active
    return [
        TravelPolicyRule(
            rule_id=r.rule_id,
            rule_type=r.rule_type,
            scope_type=r.scope_type,
            scope_value=r.scope_value,
            action=r.action,
            priority=r.priority,
            cap_override=r.cap_override,
            reason=r.reason,
            newly_signed=r.newly_signed,
            signed_at=r.signed_at,
        )
        for r in rule_rows
    ]


def bootstrap_ledger(
    ledger: StayLedger,
    policy_path: str | Path | None = None,
    baseline_path: str | Path | None = None,
) -> None:
    if ledger.get_active_policy() is None:
        cfg_file = Path(policy_path) if policy_path else default_policy_path()
        if cfg_file.is_file():
            ledger.bootstrap_from_policy_file(cfg_file)
    rev, _ = ledger.list_latest_rate_snapshots()
    if rev == 0 and baseline_path is not None:
        raw = load_json_file(baseline_path)
        if raw.get("offers"):
            ledger.upsert_rate_snapshots(raw["offers"], bump_revision=True)
        if raw.get("booking_history"):
            ledger.record_bookings(raw["booking_history"])


def execute_ranking_pipeline(
    ledger: StayLedger,
    request_payload: dict[str, Any],
    inline_offers: list[dict[str, Any]] | None = None,
    inline_bookings: list[dict[str, Any]] | None = None,
    validation_samples: list[dict[str, Any]] | None = None,
    inline_rules: list[dict[str, Any]] | None = None,
    tier_weights_override: dict[str, float] | None = None,
    persist_receipt: bool = True,
    cold_start_hotel_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Run full M1 -> M2 -> M3 -> M4 -> M5 -> M6 -> M7 pipeline for a corporate hotel search."""
    req = ItineraryRequest.from_mapping(request_payload)
    booking_records = (
        [BookingRecord.from_mapping(row) for row in inline_bookings]
        if inline_bookings is not None
        else None
    )

    m1 = ItineraryNormService(ledger=ledger)
    itinerary = m1.normalize(request=req, booking_history=booking_records)

    raw_offers = (
        [RawRoomOffer.from_mapping(item) for item in inline_offers]
        if inline_offers is not None
        else None
    )
    m2 = RateFreshnessService(ledger=ledger)
    freshness_batch = m2.filter_and_standardize(itinerary=itinerary, offers=raw_offers)

    # Resolve the effective policy rule set once (inline override or WAL active
    # version) so new-agreement signals feed both M3 exploration and M6 ruling.
    if inline_rules is not None:
        base_rules = [TravelPolicyRule.from_mapping(r) for r in inline_rules]
    else:
        base_rules = _load_effective_rules(ledger)

    explicit_cold_ids = coerce_cold_start_hotel_ids(
        cold_start_hotel_ids,
        request_payload.get("cold_start_hotel_ids"),
        request_payload.get("new_agreement_hotel_ids"),
        derive_new_agreement_hotel_ids(base_rules, request_ts=req.request_ts),
    )

    m3 = BookingScorerService()
    score_batch = m3.score_single(
        itinerary=itinerary,
        freshness_batch=freshness_batch,
        cold_start_hotel_ids=explicit_cold_ids,
    )

    val_pairs = (
        [(float(s["raw_logit"]), int(s["label"])) for s in validation_samples]
        if validation_samples
        else None
    )
    m4 = CalibrationHeadService(config=CalibrationConfig())
    calibration_batch = m4.calibrate_batch(score_batch=score_batch, validation_pairs=val_pairs)

    m5 = DistrictSpreadService(config=SpreadConfig())
    spread_result = m5.spread(calibration_batch=calibration_batch)

    # Cold-start exploration gets the same deterministic small lift mechanism as
    # preferred vendors inside tier slot selection (without overriding any
    # governing DENY/CAP/contract verdict).
    cold_hotel_ids = tuple(
        sorted({
            scored.candidate.offer.hotel_id
            for scored in score_batch.scored_offers
            if scored.cold_start_exploration
        })
    )
    exploration_rules = [
        TravelPolicyRule(
            rule_id=f"R-COLD-EXPLORE-{hotel_id}",
            rule_type="cold_start_exploration",
            scope_type="hotel_id",
            scope_value=hotel_id,
            action="BOOST",
            priority=COLD_START_RULE_PRIORITY,
            reason="新签协议零单酒店冷启探索，给予有限曝光探索",
            newly_signed=True,
        )
        for hotel_id in cold_hotel_ids
    ]
    m6 = PolicyCapperService(ledger=ledger)
    policy_result = m6.enforce_and_allocate(
        itinerary=itinerary,
        spread_result=spread_result,
        rules_override=list(base_rules) + exploration_rules,
        tier_weights_override=tier_weights_override,
    )

    m7 = StayReconcilerService(ledger=ledger)
    receipt = m7.reconcile(
        itinerary=itinerary,
        freshness_batch=freshness_batch,
        calibration_batch=calibration_batch,
        policy_result=policy_result,
        persist=persist_receipt,
    )

    ranked_slate = []
    for slot in policy_result.allocated_slots:
        offer = slot.diversified.calibrated.scored.candidate.offer
        ranked_slate.append(
            {
                "slot": slot.slot_index,
                "offer_id": offer.offer_id,
                "hotel_id": offer.hotel_id,
                "hotel_name": offer.hotel_name,
                "chain_group": offer.chain_group,
                "district": offer.district,
                "room_type": offer.room_type,
                "tier": offer.tier,
                "nightly_rate": offer.nightly_rate,
                "available_rooms": offer.available_rooms,
                "freshness_score": slot.diversified.calibrated.scored.candidate.freshness_score,
                "rate_z_score": slot.diversified.calibrated.scored.candidate.rate_z_score,
                "ips_debiased_conv": slot.diversified.calibrated.scored.ips_debiased_conv,
                "room_type_ips_conv": slot.diversified.calibrated.scored.room_type_ips_conv,
                "hotel_ips_conv": slot.diversified.calibrated.scored.hotel_ips_conv,
                "conversion_granularity": slot.diversified.calibrated.scored.conversion_granularity,
                "cold_start_exploration": slot.diversified.calibrated.scored.cold_start_exploration,
                "exploration_bonus": slot.diversified.calibrated.scored.exploration_bonus,
                "rrf_score": slot.diversified.calibrated.scored.rrf_score,
                "calibrated_prob": slot.diversified.calibrated.calibrated_prob,
                "mmr_score": slot.diversified.mmr_score,
                "policy_verdict": slot.decision.verdict,
                "winning_rule_id": slot.decision.winning_rule_id,
                "effective_cap_cny": slot.decision.effective_cap_cny,
                "boost_applied": slot.decision.boost_applied,
                "backfilled": slot.backfilled,
            }
        )

    return {
        "request_id": req.request_id,
        "itinerary": {
            "itinerary_key": itinerary.itinerary_key,
            "nights_count": itinerary.nights_count,
            "grade_cap_cny": itinerary.grade_cap_cny,
            "valid_stay_window": itinerary.diagnostic.valid_stay_window,
            "policy_version": itinerary.diagnostic.policy_version,
            "pit_records": itinerary.traveler_profile.pit_record_count,
            "future_records_excluded": itinerary.traveler_profile.future_records_excluded,
        },
        "freshness": {
            "rate_revision": freshness_batch.rate_revision,
            "fresh_count": len(freshness_batch.fresh_candidates),
            "dropped_count": len(freshness_batch.dropped_offers),
            "dropped": [asdict(d) for d in freshness_batch.dropped_offers],
            "rate_distribution": asdict(freshness_batch.rate_distribution),
            "monotonic_events": [asdict(e) for e in freshness_batch.monotonic_events],
            "price_backfills": [asdict(b) for b in freshness_batch.price_backfills],
        },
        "ranking_signals": {
            "conversion_granularity": "hotel_room_type",
            "ips_room_type_rates": dict(score_batch.ips_room_type_rates),
            "ips_hotel_rates": dict(score_batch.ips_hotel_rates),
            "cold_start_offer_ids": list(score_batch.cold_start_offer_ids),
            "cold_start_hotel_ids": list(score_batch.cold_start_hotel_ids),
            "explicit_cold_start_hotel_ids": explicit_cold_ids,
        },
        "calibration": {
            "temperature_used": calibration_batch.temperature_used,
            "fit_report": asdict(calibration_batch.fit_report) if calibration_batch.fit_report else None,
            "ood_rejected_count": len(calibration_batch.ood_rejected_offers),
            "ood_rejected": [
                {
                    "offer_id": o.scored.candidate.offer.offer_id,
                    "hotel_id": o.scored.candidate.offer.hotel_id,
                    "room_type": o.scored.candidate.offer.room_type,
                    "nightly_rate": o.scored.candidate.offer.nightly_rate,
                    "ood_reasons": list(o.ood_reasons),
                }
                for o in calibration_batch.ood_rejected_offers
            ],
        },
        "diversity": asdict(spread_result.metrics),
        "policy": {
            "policy_version": policy_result.policy_version,
            "requested_total_slots": policy_result.requested_total_slots,
            "target_tier_slots": policy_result.target_tier_slots,
            "actual_tier_slots": policy_result.actual_tier_slots,
            "blocked": [asdict(b) for b in policy_result.blocked_decisions],
        },
        "ranked_slate": ranked_slate,
        "reconciliation": StayReconcilerService.receipt_to_dict(receipt),
    }


def _open_ledger(db_path: str | None) -> StayLedger:
    resolved = db_path or os.environ.get("HOTEL_RANK_DB") or ":memory:"
    return StayLedger(resolved)


def _cmd_demo(args: argparse.Namespace) -> dict[str, Any]:
    ledger = _open_ledger(args.db)
    try:
        baseline = load_json_file(default_sample_path("baseline_hotel_offers.json"))
        bootstrap_ledger(
            ledger,
            policy_path=default_policy_path(),
            baseline_path=default_sample_path("baseline_hotel_offers.json"),
        )
        return execute_ranking_pipeline(
            ledger=ledger,
            request_payload=baseline["request"],
            validation_samples=baseline.get("calibration_validation"),
            persist_receipt=True,
        )
    finally:
        ledger.close()


def _cmd_degraded(args: argparse.Namespace) -> dict[str, Any]:
    ledger = _open_ledger(args.db)
    try:
        bootstrap_ledger(ledger, policy_path=default_policy_path())
        dirty = load_json_file(default_sample_path("degraded_itineraries.json"))
        return execute_ranking_pipeline(
            ledger=ledger,
            request_payload=dirty["request"],
            inline_offers=dirty["offers"],
            inline_bookings=dirty["booking_history"],
            inline_rules=dirty.get("conflicting_rules_shuffled"),
            persist_receipt=True,
        )
    finally:
        ledger.close()


def _cmd_update_rates(args: argparse.Namespace) -> dict[str, Any]:
    ledger = _open_ledger(args.db)
    try:
        bootstrap_ledger(
            ledger,
            policy_path=default_policy_path(),
            baseline_path=default_sample_path("baseline_hotel_offers.json"),
        )
        src_path = Path(args.input) if args.input else default_sample_path("rate_policy_updates.json")
        payload = load_json_file(src_path)
        updates = payload.get("rate_updates", payload if isinstance(payload, list) else [])
        ingestion = ledger.ingest_rate_snapshots(updates, bump_revision=True)
        baseline = load_json_file(default_sample_path("baseline_hotel_offers.json"))
        ranked = execute_ranking_pipeline(
            ledger=ledger,
            request_payload=baseline["request"],
            validation_samples=baseline.get("calibration_validation"),
            persist_receipt=True,
        )
        return {
            "updated_offers": len(updates),
            "new_rate_revision": ingestion.rate_revision,
            "monotonic_ingestion": {
                "state_applied": len(ingestion.state_applied),
                "late_state_suppressed": [asdict(e) for e in ingestion.late_state_suppressed],
                "price_backfills": [asdict(b) for b in ingestion.price_backfills],
            },
            "reconciliation": ranked["reconciliation"],
            "ranked_slate": ranked["ranked_slate"],
        }
    finally:
        ledger.close()


def _cmd_update_policy(args: argparse.Namespace) -> dict[str, Any]:
    ledger = _open_ledger(args.db)
    try:
        bootstrap_ledger(
            ledger,
            policy_path=default_policy_path(),
            baseline_path=default_sample_path("baseline_hotel_offers.json"),
        )
        src_path = Path(args.input) if args.input else default_sample_path("rate_policy_updates.json")
        payload = load_json_file(src_path)
        pol = payload.get("policy_update", payload)
        version_row = ledger.publish_policy_version(
            version_id=str(pol["version_id"]),
            policy_label=str(pol.get("policy_label", pol["version_id"])),
            grade_caps_cny=pol["grade_caps_cny"],
            tier_slot_weights=pol["tier_slot_weights"],
            rules=list(pol.get("rules", [])),
            created_at=pol.get("created_at"),
            activate=True,
        )
        baseline = load_json_file(default_sample_path("baseline_hotel_offers.json"))
        ranked = execute_ranking_pipeline(
            ledger=ledger,
            request_payload=baseline["request"],
            validation_samples=baseline.get("calibration_validation"),
            persist_receipt=True,
        )
        return {
            "published_policy": asdict(version_row),
            "reconciliation": ranked["reconciliation"],
            "ranked_slate": ranked["ranked_slate"],
        }
    finally:
        ledger.close()


def _cmd_rank(args: argparse.Namespace) -> dict[str, Any]:
    ledger = _open_ledger(args.db)
    try:
        src_path = Path(args.input) if args.input else default_sample_path("baseline_hotel_offers.json")
        payload = load_json_file(src_path)
        bootstrap_ledger(
            ledger,
            policy_path=default_policy_path(),
            baseline_path=default_sample_path("baseline_hotel_offers.json"),
        )
        ingestion_report = None
        rate_updates = payload.get("rate_updates")
        if isinstance(rate_updates, list) and rate_updates:
            report = ledger.ingest_rate_snapshots(
                rate_updates,
                bump_revision=True,
                request_ts=payload.get("request", {}).get("request_ts") if isinstance(payload.get("request"), dict) else None,
            )
            ingestion_report = {
                "rate_revision": report.rate_revision,
                "state_applied": [asdict(e) for e in report.state_applied],
                "late_state_suppressed": [asdict(e) for e in report.late_state_suppressed],
                "price_backfills": [asdict(b) for b in report.price_backfills],
            }
        result = execute_ranking_pipeline(
            ledger=ledger,
            request_payload=payload["request"],
            inline_offers=payload.get("offers"),
            inline_bookings=payload.get("booking_history"),
            validation_samples=payload.get("calibration_validation"),
            inline_rules=payload.get("rules"),
            persist_receipt=True,
            cold_start_hotel_ids=coerce_cold_start_hotel_ids(
                payload.get("cold_start_hotel_ids"),
                payload.get("new_agreement_hotel_ids"),
            ),
        )
        if ingestion_report is not None:
            result["rate_ingestion"] = ingestion_report
        return result
    finally:
        ledger.close()


def _cmd_reconcile(args: argparse.Namespace) -> dict[str, Any]:
    ledger = _open_ledger(args.db)
    try:
        bootstrap_ledger(
            ledger,
            policy_path=default_policy_path(),
            baseline_path=default_sample_path("baseline_hotel_offers.json"),
        )
        service = StayReconcilerService(ledger=ledger)
        receipts = service.recent_receipts(limit=args.limit)
        if not receipts:
            baseline = load_json_file(default_sample_path("baseline_hotel_offers.json"))
            execute_ranking_pipeline(
                ledger=ledger,
                request_payload=baseline["request"],
                validation_samples=baseline.get("calibration_validation"),
                persist_receipt=True,
            )
            receipts = service.recent_receipts(limit=args.limit)
        return {
            "ledger_summary": ledger.snapshot_summary(),
            "receipts": receipts,
        }
    finally:
        ledger.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hotel-offer-rank",
        description="Corporate travel hotel offer precision ranking and reconciliation CLI",
    )
    parser.add_argument("--db", default=None, help="SQLite WAL database path (default :memory:)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run baseline hotel offer ranking and reconciliation demo")
    sub.add_parser("degraded", help="Run dirty/degraded itinerary and OOD rejection demo")

    up_rates = sub.add_parser("update-rates", help="Apply real-time room rate/inventory revision")
    up_rates.add_argument("--input", default=None, help="Path to rate update JSON file")

    up_pol = sub.add_parser("update-policy", help="Publish a new corporate travel policy version")
    up_pol.add_argument("--input", default=None, help="Path to policy update JSON file")

    rank_cmd = sub.add_parser("rank", help="Rank offers for a travel request JSON payload")
    rank_cmd.add_argument("--input", default=None, help="Path to search request JSON file")

    rec_cmd = sub.add_parser("reconcile", help="Inspect WAL ledger status and reconciliation receipts")
    rec_cmd.add_argument("--limit", type=int, default=10, help="Max receipts to return")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "demo": _cmd_demo,
        "degraded": _cmd_degraded,
        "update-rates": _cmd_update_rates,
        "update-policy": _cmd_update_policy,
        "rank": _cmd_rank,
        "reconcile": _cmd_reconcile,
    }
    output = handlers[args.command](args)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
