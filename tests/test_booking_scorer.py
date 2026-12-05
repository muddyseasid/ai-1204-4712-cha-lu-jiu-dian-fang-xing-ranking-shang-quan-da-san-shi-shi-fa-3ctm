"""Unit tests for M3 booking_scorer (TRAP-50 IPS debiasing & RRF scale invariance, TRAP-53 batch invariance)."""

from __future__ import annotations

import unittest

from hotel_offer_rank.booking_scorer import BookingScorerService, ChannelWeights
from hotel_offer_rank.itinerary_norm import (
    BookingRecord,
    ItineraryNormService,
    ItineraryRequest,
)
from hotel_offer_rank.rate_freshness import RateFreshnessService, RawRoomOffer


def _make_setup(request_id: str, traveler_id: str, district: str = "lujiazui"):
    req = ItineraryRequest(
        request_id=request_id,
        traveler_id=traveler_id,
        employee_grade="P6",
        city_code="SHA",
        city_tier="tier1",
        target_district=district,
        check_in="2026-05-20",
        check_out="2026-05-23",
        rooms_needed=1,
        requested_slots=6,
        request_ts="2026-05-18T09:30:00Z",
    )
    history = [
        BookingRecord("BK-1", traveler_id, "HTL-A", "business_king", "2026-05-01T10:00:00Z", 2, 1, 1, 580.0),
        BookingRecord("BK-2", traveler_id, "HTL-B", "business_king", "2026-05-02T10:00:00Z", 2, 1, 7, 570.0),
        BookingRecord("BK-3", "EMP-OTHER", "HTL-A", "business_king", "2026-05-05T10:00:00Z", 2, 0, 1, 580.0),
        BookingRecord("BK-4", "EMP-OTHER", "HTL-B", "business_king", "2026-05-06T10:00:00Z", 2, 0, 1, 570.0),
    ]
    itinerary = ItineraryNormService().normalize(
        req,
        booking_history=history,
        grade_caps_override={"tier1": {"P6": 620.0}},
    )
    offers = [
        RawRoomOffer(
            "O-1", "HTL-A", "Alpha", "HuayuInn", "lujiazui", "business_king", "comfort",
            580.0, 5, "2026-05-20", "2026-05-24", "2026-05-18T09:28:00Z", 900, 0.8, 0.12, 0.80,
        ),
        RawRoomOffer(
            "O-2", "HTL-B", "Beta", "JinhaiHotels", "zhangjiang", "business_king", "comfort",
            540.0, 7, "2026-05-20", "2026-05-24", "2026-05-18T09:29:00Z", 900, 1.4, 0.10, 0.78,
        ),
        RawRoomOffer(
            "O-3", "HTL-C", "Gamma", "BaiheExpress", "xujiahui", "standard_queen", "economy",
            420.0, 9, "2026-05-20", "2026-05-24", "2026-05-18T09:26:00Z", 900, 2.5, 0.09, 0.74,
        ),
    ]
    fresh = RateFreshnessService().filter_and_standardize(itinerary, offers=offers)
    return itinerary, fresh


class TestBookingScorer(unittest.TestCase):
    def test_ips_debiasing_lifts_low_position_conversions_over_slot_one_bias(self) -> None:
        """TRAP-50: hotel converting at deep slot rank 7 gets higher IPS debiased rate than slot 1."""
        history = [
            BookingRecord("B1", "E1", "HTL-TOP", "business_king", "2026-05-01T10:00:00Z", 1, 1, 1, 550.0),
            BookingRecord("B2", "E2", "HTL-TOP", "business_king", "2026-05-02T10:00:00Z", 1, 0, 1, 550.0),
            BookingRecord("B3", "E1", "HTL-DEEP", "business_king", "2026-05-01T10:00:00Z", 1, 1, 7, 550.0),
            BookingRecord("B4", "E2", "HTL-DEEP", "business_king", "2026-05-02T10:00:00Z", 1, 0, 1, 550.0),
        ]
        rates = BookingScorerService.estimate_ips_rates(history, prior_rate=0.30)
        self.assertGreater(rates["HTL-DEEP"], rates["HTL-TOP"])
        self.assertLess(
            BookingScorerService.propensity_at_rank(7),
            BookingScorerService.propensity_at_rank(1),
        )

    def test_rrf_fusion_invariant_to_single_channel_rescaling(self) -> None:
        """TRAP-50: multiplying one heterogeneous channel's scores by 1000x or 0.001x keeps RRF order identical."""
        itinerary, fresh = _make_setup("REQ-RRF", "EMP-3001")
        scorer = BookingScorerService(weights=ChannelWeights(), rrf_k=60)
        base = scorer.score_single(itinerary, fresh)
        scaled_up = scorer.score_single(itinerary, fresh, channel_scales={"rate_value": 1000.0})
        scaled_down = scorer.score_single(itinerary, fresh, channel_scales={"freshness": 0.001})

        base_pairs = [(o.candidate.offer.offer_id, o.rrf_score) for o in base.scored_offers]
        up_pairs = [(o.candidate.offer.offer_id, o.rrf_score) for o in scaled_up.scored_offers]
        down_pairs = [(o.candidate.offer.offer_id, o.rrf_score) for o in scaled_down.scored_offers]
        self.assertEqual(base_pairs, up_pairs)
        self.assertEqual(base_pairs, down_pairs)

    def test_batch_scoring_exact_invariance_vs_single_query(self) -> None:
        """TRAP-53: scoring a query inside a multi-query batch matches scoring it alone bit-for-bit."""
        q1 = _make_setup("REQ-Q1", "EMP-3001", district="lujiazui")
        q2 = _make_setup("REQ-Q2", "EMP-3002", district="zhangjiang")
        q3 = _make_setup("REQ-Q3", "EMP-3003", district="xujiahui")
        scorer = BookingScorerService()

        single_q1 = scorer.score_single(*q1)
        single_q2 = scorer.score_single(*q2)
        batched = scorer.score_batch([q1, q2, q3])

        self.assertEqual(len(batched), 3)
        self.assertEqual(
            [(o.candidate.offer.offer_id, o.rrf_score, o.raw_booking_logit) for o in single_q1.scored_offers],
            [(o.candidate.offer.offer_id, o.rrf_score, o.raw_booking_logit) for o in batched[0].scored_offers],
        )
        self.assertEqual(
            [(o.candidate.offer.offer_id, o.rrf_score, o.raw_booking_logit) for o in single_q2.scored_offers],
            [(o.candidate.offer.offer_id, o.rrf_score, o.raw_booking_logit) for o in batched[1].scored_offers],
        )

    def test_batch_order_permutation_preserves_scores_and_ranking(self) -> None:
        """TRAP-53: reversing query order inside a batch does not alter any query's output."""
        q1 = _make_setup("REQ-P1", "EMP-3011", district="lujiazui")
        q2 = _make_setup("REQ-P2", "EMP-3012", district="xujiahui")
        scorer = BookingScorerService()

        forward = scorer.score_batch([q1, q2])
        reversed_batch = scorer.score_batch([q2, q1])
        self.assertEqual(forward[0], reversed_batch[1])
        self.assertEqual(forward[1], reversed_batch[0])

    def test_empty_fresh_batch_returns_empty_scores(self) -> None:
        itinerary, _ = _make_setup("REQ-EMPTY", "EMP-3099")
        empty_fresh = RateFreshnessService().filter_and_standardize(itinerary, offers=[])
        batch = BookingScorerService().score_single(itinerary, empty_fresh)
        self.assertEqual(batch.scored_offers, ())

    def test_pit_repeat_stay_bonus_lifts_relevance(self) -> None:
        itinerary, fresh = _make_setup("REQ-REP", "EMP-3001", district="zhangjiang")
        batch = BookingScorerService().score_single(itinerary, fresh)
        by_id = {o.candidate.offer.offer_id: o for o in batch.scored_offers}
        self.assertGreater(by_id["O-2"].relevance_score, by_id["O-3"].relevance_score)


if __name__ == "__main__":
    unittest.main()
