"""Unit tests for M1 itinerary_norm (TRAP-23 half-open stay window, TRAP-42 PIT join)."""

from __future__ import annotations

import unittest

from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.itinerary_norm import (
    BookingRecord,
    ItineraryNormService,
    ItineraryRequest,
)


def _sample_request(
    check_in: str = "2026-05-20",
    check_out: str = "2026-05-23",
    request_ts: str = "2026-05-18T09:30:00Z",
) -> ItineraryRequest:
    return ItineraryRequest(
        request_id="REQ-ITIN-001",
        traveler_id="EMP-1001",
        employee_grade="P6",
        city_code="SHA",
        city_tier="tier1",
        target_district="lujiazui",
        check_in=check_in,
        check_out=check_out,
        rooms_needed=1,
        requested_slots=8,
        request_ts=request_ts,
    )


class TestItineraryNorm(unittest.TestCase):
    def test_half_open_stay_nights_adjacent_no_overlap(self) -> None:
        """TRAP-23: [check_in, check_out) yields exact nights and adjacent trips do not overlap."""
        service = ItineraryNormService()
        norm_a = service.normalize(
            _sample_request(check_in="2026-05-20", check_out="2026-05-23"),
            grade_caps_override={"tier1": {"P6": 620.0}},
        )
        norm_b = service.normalize(
            _sample_request(check_in="2026-05-23", check_out="2026-05-25"),
            grade_caps_override={"tier1": {"P6": 620.0}},
        )
        self.assertEqual(norm_a.nights_count, 3)
        self.assertEqual(norm_b.nights_count, 2)
        self.assertEqual(norm_a.night_spans[-1].night_end, "2026-05-23")
        self.assertEqual(norm_b.night_spans[0].night_start, "2026-05-23")
        self.assertFalse(
            service.check_stay_overlap("2026-05-20", "2026-05-23", "2026-05-23", "2026-05-25")
        )
        self.assertTrue(
            service.check_stay_overlap("2026-05-20", "2026-05-23", "2026-05-22", "2026-05-25")
        )

    def test_quote_validity_covers_half_open_stay_window(self) -> None:
        """TRAP-23: quote [valid_from, valid_until) must cover every night in [check_in, check_out)."""
        service = ItineraryNormService()
        self.assertTrue(
            service.check_quote_coverage("2026-05-20", "2026-05-23", "2026-05-20", "2026-05-23")
        )
        self.assertFalse(
            service.check_quote_coverage("2026-05-20", "2026-05-22", "2026-05-20", "2026-05-23")
        )
        self.assertFalse(
            service.check_quote_coverage("2026-05-21", "2026-05-24", "2026-05-20", "2026-05-23")
        )

    def test_non_positive_stay_window_marked_degraded(self) -> None:
        """TRAP-23: same-day or inverted check-out <= check-in is safely rejected as degraded."""
        service = ItineraryNormService()
        same_day = service.normalize(
            _sample_request(check_in="2026-05-20", check_out="2026-05-20"),
            grade_caps_override={"tier1": {"P6": 620.0}},
        )
        self.assertFalse(same_day.diagnostic.valid_stay_window)
        self.assertEqual(same_day.nights_count, 0)
        self.assertIn("non_positive_stay_window", same_day.diagnostic.degraded_reasons)

    def test_pit_traveler_profile_excludes_future_bookings(self) -> None:
        """TRAP-42: bookings with booked_at > request_ts are excluded before feature aggregation."""
        service = ItineraryNormService()
        history = [
            BookingRecord("B1", "EMP-1001", "HTL-A", "business_king", "2026-05-10T10:00:00Z", 2, 1, 3, 520.0),
            BookingRecord("B2", "EMP-1001", "HTL-B", "standard_queen", "2026-05-18T09:30:00Z", 1, 0, 1, 480.0),
            BookingRecord("B3", "EMP-1001", "HTL-C", "executive_king", "2026-05-18T09:30:01Z", 3, 1, 1, 950.0),
        ]
        norm = service.normalize(
            _sample_request(request_ts="2026-05-18T09:30:00Z"),
            booking_history=history,
            grade_caps_override={"tier1": {"P6": 620.0}},
        )
        self.assertEqual(norm.traveler_profile.pit_record_count, 2)
        self.assertEqual(norm.traveler_profile.future_records_excluded, 1)
        self.assertNotIn("HTL-C", norm.traveler_profile.hotel_repeat_counts)
        self.assertEqual(norm.traveler_profile.avg_nightly_spend, 520.0)

    def test_mutating_future_booking_logs_does_not_change_features(self) -> None:
        """TRAP-42: altering or adding future booking records leaves current PIT features identical."""
        service = ItineraryNormService()
        past_only = [
            BookingRecord("B1", "EMP-1001", "HTL-A", "business_king", "2026-05-01T08:00:00Z", 2, 1, 4, 540.0),
            BookingRecord("B2", "EMP-1001", "HTL-B", "business_king", "2026-05-12T12:00:00Z", 2, 0, 2, 580.0),
        ]
        with_future_mutations = past_only + [
            BookingRecord("BF1", "EMP-1001", "HTL-Z", "junior_suite", "2026-05-19T00:00:00Z", 4, 1, 1, 1800.0),
            BookingRecord("BF2", "EMP-1001", "HTL-A", "business_king", "2026-06-01T10:00:00Z", 5, 1, 1, 2200.0),
        ]
        res_clean = service.normalize(
            _sample_request(request_ts="2026-05-18T09:30:00Z"),
            booking_history=past_only,
            grade_caps_override={"tier1": {"P6": 620.0}},
        )
        res_mutated = service.normalize(
            _sample_request(request_ts="2026-05-18T09:30:00Z"),
            booking_history=with_future_mutations,
            grade_caps_override={"tier1": {"P6": 620.0}},
        )
        self.assertEqual(
            res_clean.traveler_profile.historical_conversion_rate,
            res_mutated.traveler_profile.historical_conversion_rate,
        )
        self.assertEqual(
            res_clean.traveler_profile.avg_nightly_spend,
            res_mutated.traveler_profile.avg_nightly_spend,
        )
        self.assertEqual(
            res_clean.traveler_profile.hotel_repeat_counts,
            res_mutated.traveler_profile.hotel_repeat_counts,
        )
        self.assertEqual(res_mutated.traveler_profile.future_records_excluded, 2)

    def test_grade_cap_lookup_from_ledger_and_fallback(self) -> None:
        ledger = StayLedger(":memory:")
        try:
            ledger.publish_policy_version(
                version_id="pol-test-v1",
                policy_label="test",
                grade_caps_cny={"tier1": {"P6": 640.0, "P7": 850.0}},
                tier_slot_weights={"economy": 1, "comfort": 1, "upscale": 1},
                rules=[],
            )
            service = ItineraryNormService(ledger=ledger)
            norm = service.normalize(_sample_request())
            self.assertEqual(norm.grade_cap_cny, 640.0)
            self.assertEqual(norm.diagnostic.policy_version, "pol-test-v1")

            unknown_req = ItineraryRequest(
                request_id="REQ-UNK",
                traveler_id="EMP-1002",
                employee_grade="P99",
                city_code="SHA",
                city_tier="tier1",
                target_district="lujiazui",
                check_in="2026-05-20",
                check_out="2026-05-22",
                rooms_needed=1,
                requested_slots=5,
                request_ts="2026-05-18T09:30:00Z",
            )
            fallback_norm = service.normalize(unknown_req)
            self.assertEqual(fallback_norm.grade_cap_cny, 640.0)
            self.assertIn("unknown_employee_grade:P99", fallback_norm.diagnostic.degraded_reasons)
        finally:
            ledger.close()


if __name__ == "__main__":
    unittest.main()
