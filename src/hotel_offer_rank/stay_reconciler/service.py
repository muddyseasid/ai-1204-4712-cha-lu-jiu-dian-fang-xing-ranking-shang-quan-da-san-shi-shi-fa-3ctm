"""Service entry point for M7 stay reconciliation, invariant auditing, and receipt persistence."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from hotel_offer_rank.calibration_head.contracts import CalibrationBatch
from hotel_offer_rank.core.stay_ledger import ReconciliationRow, StayLedger
from hotel_offer_rank.itinerary_norm.contracts import NormalizedItinerary
from hotel_offer_rank.policy_capper.contracts import PolicyCappingResult
from hotel_offer_rank.rate_freshness.contracts import RateFreshnessBatch
from hotel_offer_rank.stay_reconciler.audit_verifier import verify_and_build_receipt
from hotel_offer_rank.stay_reconciler.contracts import ReconciliationReceipt


class StayReconcilerService:
    """Reconciles ranking outcomes against policy/inventory versions and persists WAL receipts."""

    def __init__(self, ledger: StayLedger | None = None) -> None:
        self._ledger = ledger

    def reconcile(
        self,
        itinerary: NormalizedItinerary,
        freshness_batch: RateFreshnessBatch,
        calibration_batch: CalibrationBatch,
        policy_result: PolicyCappingResult,
        persist: bool = True,
    ) -> ReconciliationReceipt:
        previous = (
            self._ledger.get_latest_receipt(itinerary_key=itinerary.itinerary_key)
            if self._ledger is not None
            else None
        )
        receipt = verify_and_build_receipt(
            itinerary=itinerary,
            freshness_batch=freshness_batch,
            calibration_batch=calibration_batch,
            policy_result=policy_result,
            previous_receipt=previous,
        )

        if persist and self._ledger is not None:
            row = ReconciliationRow(
                receipt_id=receipt.receipt_id,
                request_id=receipt.request_id,
                itinerary_key=receipt.itinerary_key,
                policy_version=receipt.policy_version,
                rate_revision=receipt.rate_revision,
                total_slots=receipt.requested_total_slots,
                allocated_slots=receipt.allocated_slot_count,
                ood_rejected=receipt.ood_rejected_count,
                stale_dropped=receipt.stale_dropped_count,
                quota_conserved=receipt.quota_conserved,
                digest=receipt.digest,
                payload={
                    "allocated_offer_ids": list(receipt.allocated_offer_ids),
                    "target_tier_slots": dict(receipt.target_tier_slots),
                    "actual_tier_slots": dict(receipt.actual_tier_slots),
                    "diff": asdict(receipt.diff),
                    "findings": [asdict(f) for f in receipt.findings],
                    "metadata": dict(receipt.metadata),
                },
                recorded_at=receipt.recorded_at,
            )
            self._ledger.save_reconciliation_receipt(row)

        return receipt

    def recent_receipts(self, limit: int = 10) -> list[dict[str, Any]]:
        if self._ledger is None:
            return []
        return [asdict(r) for r in self._ledger.list_receipts(limit=limit)]

    @staticmethod
    def receipt_to_dict(receipt: ReconciliationReceipt) -> dict[str, Any]:
        return asdict(receipt)
