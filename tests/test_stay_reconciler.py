"""Unit tests for M7 stay_reconciler policy tracking, quota conservation checks, and WAL receipts."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from hotel_offer_rank.booking_scorer import BookingScorerService
from hotel_offer_rank.calibration_head import CalibrationBatch, CalibrationHeadService
from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.district_spread import DistrictSpreadService
from hotel_offer_rank.itinerary_norm import ItineraryNormService, ItineraryRequest
from hotel_offer_rank.policy_capper import PolicyCapperService, PolicyCappingResult, TravelPolicyRule
from hotel_offer_rank.rate_freshness import RateFreshnessService, RawRoomOffer
from hotel_offer_rank.stay_reconciler import StayReconcilerService


def _run_modules_up_to_m6(ledger: StayLedger, offers: list[RawRoomOffer], requested_slots: int = 5):
    req = ItineraryRequest(
        request_id="REQ-REC-1",
        traveler_id="EMP-7001",
        employee_grade="P6",
        city_code="SHA",
        city_tier="tier1",
        target_district="lujiazui",
        check_in="2026-05-20",
        check_out="2026-05-23",
        rooms_needed=1,
        requested_slots=requested_slots,
        request_ts="2026-05-18T09:30:00Z",
    )
    itinerary = ItineraryNormService(ledger=ledger).normalize(req)
    fresh = RateFreshnessService(ledger=ledger).filter_and_standardize(itinerary, offers=offers)
    scored = BookingScorerService().score_single(itinerary, fresh)
    cal = CalibrationHeadService().calibrate_batch(scored)
    spread = DistrictSpreadService().spread(cal)
    pol = PolicyCapperService(ledger=ledger).enforce_and_allocate(itinerary, spread)
    return itinerary, fresh, cal, pol


def _sample_offers(include_ood: bool = False) -> list[RawRoomOffer]:
    items = [
        RawRoomOffer("O1", "H1", "Hotel 1", "HuayuInn", "lujiazui", "business_king", "comfort", 560.0, 5, "2026-05-20", "2026-05-24", "2026-05-18T09:28:00Z", 900, 0.7, 0.11, 0.85, revision=1),
        RawRoomOffer("O2", "H2", "Hotel 2", "JinhaiHotels", "zhangjiang", "standard_queen", "economy", 430.0, 6, "2026-05-20", "2026-05-24", "2026-05-18T09:27:00Z", 900, 1.8, 0.10, 0.80, revision=1),
        RawRoomOffer("O3", "H3", "Hotel 3", "YuntingSuites", "jingan", "executive_king", "upscale", 600.0, 3, "2026-05-20", "2026-05-24", "2026-05-18T09:29:00Z", 900, 2.1, 0.12, 0.78, revision=1),
    ]
    if include_ood:
        items.append(
            RawRoomOffer("O-OOD", "H9", "Villa", "Mystery", "lujiazui", "helipad_villa", "upscale", 9500.0, 2, "2026-05-20", "2026-05-24", "2026-05-18T09:29:00Z", 900, 0.5, 0.25, 0.95, revision=1)
        )
    return items


class TestStayReconciler(unittest.TestCase):
    def _new_ledger(self, db_path: str = ":memory:") -> StayLedger:
        ledger = StayLedger(db_path)
        ledger.publish_policy_version(
            version_id="pol-v1",
            policy_label="V1",
            grade_caps_cny={"tier1": {"P6": 620.0}},
            tier_slot_weights={"economy": 2, "comfort": 2, "upscale": 1},
            rules=[
                {
                    "rule_id": "R-CAP",
                    "rule_type": "grade_cap",
                    "scope_type": "all",
                    "scope_value": "*",
                    "action": "CAP_CHECK",
                    "priority": 60,
                    "cap_override": None,
                    "reason": "cap",
                }
            ],
        )
        return ledger

    def test_reconciler_passes_clean_conserved_slate(self) -> None:
        ledger = self._new_ledger()
        try:
            itinerary, fresh, cal, pol = _run_modules_up_to_m6(ledger, _sample_offers(include_ood=True))
            receipt = StayReconcilerService(ledger=ledger).reconcile(itinerary, fresh, cal, pol)
            self.assertTrue(receipt.passed_all_checks)
            self.assertTrue(receipt.quota_conserved)
            self.assertEqual(receipt.ood_rejected_count, 1)
            self.assertEqual(receipt.policy_version, "pol-v1")
            self.assertNotIn("O-OOD", receipt.allocated_offer_ids)
        finally:
            ledger.close()

    def test_reconciler_flags_quota_conservation_violation(self) -> None:
        ledger = self._new_ledger()
        try:
            itinerary, fresh, cal, pol = _run_modules_up_to_m6(ledger, _sample_offers())
            broken_pol = PolicyCappingResult(
                request_id=pol.request_id,
                policy_version=pol.policy_version,
                requested_total_slots=5,
                target_tier_slots={"economy": 1, "comfort": 1, "upscale": 1},
                actual_tier_slots=pol.actual_tier_slots,
                allocated_slots=pol.allocated_slots,
                blocked_decisions=pol.blocked_decisions,
                all_decisions=pol.all_decisions,
            )
            receipt = StayReconcilerService(ledger=ledger).reconcile(itinerary, fresh, cal, broken_pol, persist=False)
            self.assertFalse(receipt.quota_conserved)
            self.assertFalse(receipt.passed_all_checks)
            self.assertTrue(any(f.code == "QUOTA_NOT_CONSERVED" for f in receipt.findings))
        finally:
            ledger.close()

    def test_reconciler_flags_ood_and_stale_offer_leaks(self) -> None:
        ledger = self._new_ledger()
        try:
            itinerary, fresh, cal, pol = _run_modules_up_to_m6(ledger, _sample_offers())
            leaked_cal = CalibrationBatch(
                request_id=cal.request_id,
                temperature_used=cal.temperature_used,
                eligible_offers=cal.eligible_offers,
                ood_rejected_offers=(cal.eligible_offers[0],),
                fit_report=None,
            )
            receipt = StayReconcilerService(ledger=ledger).reconcile(itinerary, fresh, leaked_cal, pol, persist=False)
            self.assertFalse(receipt.passed_all_checks)
            self.assertTrue(any(f.code == "OOD_OFFER_LEAK" for f in receipt.findings))
        finally:
            ledger.close()

    def test_reconciler_persists_wal_receipt_and_tracks_state_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "ledger.sqlite3"
            ledger = self._new_ledger(str(db_file))
            try:
                self.assertEqual(ledger.journal_mode().lower(), "wal")
                svc = StayReconcilerService(ledger=ledger)
                it1, fr1, ca1, po1 = _run_modules_up_to_m6(ledger, _sample_offers())
                r1 = svc.reconcile(it1, fr1, ca1, po1, persist=True)
                self.assertFalse(r1.diff.has_previous)

                # Publish v2 policy and mark O1 sold out at revision 2
                ledger.publish_policy_version(
                    version_id="pol-v2",
                    policy_label="V2",
                    grade_caps_cny={"tier1": {"P6": 620.0}},
                    tier_slot_weights={"economy": 2, "comfort": 2, "upscale": 1},
                    rules=[],
                )
                updated_offers = [
                    RawRoomOffer("O1", "H1", "Hotel 1", "HuayuInn", "lujiazui", "business_king", "comfort", 560.0, 0, "2026-05-20", "2026-05-24", "2026-05-18T09:29:00Z", 900, 0.7, 0.11, 0.85, revision=2),
                    RawRoomOffer("O2", "H2", "Hotel 2", "JinhaiHotels", "zhangjiang", "standard_queen", "economy", 430.0, 6, "2026-05-20", "2026-05-24", "2026-05-18T09:27:00Z", 900, 1.8, 0.10, 0.80, revision=2),
                    RawRoomOffer("O3", "H3", "Hotel 3", "YuntingSuites", "jingan", "executive_king", "upscale", 600.0, 3, "2026-05-20", "2026-05-24", "2026-05-18T09:29:00Z", 900, 2.1, 0.12, 0.78, revision=2),
                ]
                it2, fr2, ca2, po2 = _run_modules_up_to_m6(ledger, updated_offers)
                r2 = svc.reconcile(it2, fr2, ca2, po2, persist=True)
                self.assertTrue(r2.diff.has_previous)
                self.assertTrue(r2.diff.policy_version_changed)
                self.assertTrue(r2.diff.rate_revision_changed)
                self.assertIn("O1", r2.diff.removed_offer_ids)
                self.assertEqual(len(svc.recent_receipts(limit=5)), 2)
            finally:
                ledger.close()

    def test_reconciler_digest_deterministic_for_identical_state(self) -> None:
        ledger = self._new_ledger()
        try:
            itinerary, fresh, cal, pol = _run_modules_up_to_m6(ledger, _sample_offers())
            svc = StayReconcilerService(ledger=ledger)
            r1 = svc.reconcile(itinerary, fresh, cal, pol, persist=False)
            r2 = svc.reconcile(itinerary, fresh, cal, pol, persist=False)
            self.assertEqual(r1.digest, r2.digest)
            self.assertEqual(r1.receipt_id, r2.receipt_id)
        finally:
            ledger.close()


if __name__ == "__main__":
    unittest.main()
