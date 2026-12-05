"""CLI orchestration and subcommands for corporate travel hotel offer ranking."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from hotel_offer_rank.booking_scorer import BookingScorerService
from hotel_offer_rank.calibration_head import CalibrationConfig, CalibrationHeadService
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

    m3 = BookingScorerService()
    score_batch = m3.score_single(itinerary=itinerary, freshness_batch=freshness_batch)

    val_pairs = (
        [(float(s["raw_logit"]), int(s["label"])) for s in validation_samples]
        if validation_samples
        else None
    )
    m4 = CalibrationHeadService(config=CalibrationConfig())
    calibration_batch = m4.calibrate_batch(score_batch=score_batch, validation_pairs=val_pairs)

    m5 = DistrictSpreadService(config=SpreadConfig())
    spread_result = m5.spread(calibration_batch=calibration_batch)

    rules_override = (
        [TravelPolicyRule.from_mapping(r) for r in inline_rules]
        if inline_rules is not None
        else None
    )
    m6 = PolicyCapperService(ledger=ledger)
    policy_result = m6.enforce_and_allocate(
        itinerary=itinerary,
        spread_result=spread_result,
        rules_override=rules_override,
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
                "rrf_score": slot.diversified.calibrated.scored.rrf_score,
                "calibrated_prob": slot.diversified.calibrated.calibrated_prob,
                "mmr_score": slot.diversified.mmr_score,
                "policy_verdict": slot.decision.verdict,
                "winning_rule_id": slot.decision.winning_rule_id,
                "effective_cap_cny": slot.decision.effective_cap_cny,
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
        new_rev = ledger.upsert_rate_snapshots(updates, bump_revision=True)
        baseline = load_json_file(default_sample_path("baseline_hotel_offers.json"))
        ranked = execute_ranking_pipeline(
            ledger=ledger,
            request_payload=baseline["request"],
            validation_samples=baseline.get("calibration_validation"),
            persist_receipt=True,
        )
        return {
            "updated_offers": len(updates),
            "new_rate_revision": new_rev,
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
        return execute_ranking_pipeline(
            ledger=ledger,
            request_payload=payload["request"],
            inline_offers=payload.get("offers"),
            inline_bookings=payload.get("booking_history"),
            validation_samples=payload.get("calibration_validation"),
            persist_receipt=True,
        )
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
