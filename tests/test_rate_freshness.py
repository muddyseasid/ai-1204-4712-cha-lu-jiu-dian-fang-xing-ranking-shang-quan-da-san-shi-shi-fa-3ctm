"""Unit tests for M2 rate_freshness (TRAP-32 Welford standardization, TTL decay, TRAP-23 coverage)."""

from __future__ import annotations

import math
import unittest

from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.itinerary_norm import ItineraryNormService, ItineraryRequest
from hotel_offer_rank.rate_freshness import RateFreshnessService, RawRoomOffer


def _build_itinerary(request_ts: str = "2026-05-18T09:30:00Z"):
    req = ItineraryRequest(
        request_id="REQ-RF-001",
        traveler_id="EMP-2001",
        employee_grade="P6",
        city_code="SHA",
        city_tier="tier1",
        target_district="lujiazui",
        check_in="2026-05-20",
        check_out="2026-05-23",
        rooms_needed=1,
        requested_slots=6,
        request_ts=request_ts,
    )
    return ItineraryNormService().normalize(req, grade_caps_override={"tier1": {"P6": 620.0}})


def _make_offer(
    offer_id: str,
    nightly_rate: float = 550.0,
    available_rooms: int = 5,
    observed_at: str = "2026-05-18T09:28:00Z",
    valid_from: str = "2026-05-20",
    valid_until: str = "2026-05-23",
    quote_ttl_sec: int = 900,
) -> RawRoomOffer:
    return RawRoomOffer(
        offer_id=offer_id,
        hotel_id=f"HTL-{offer_id}",
        hotel_name=f"Hotel {offer_id}",
        chain_group="HuayuInn",
        district="lujiazui",
        room_type="business_king",
        tier="comfort",
        nightly_rate=nightly_rate,
        available_rooms=available_rooms,
        valid_from=valid_from,
        valid_until=valid_until,
        observed_at=observed_at,
        quote_ttl_sec=quote_ttl_sec,
    )


class TestRateFreshness(unittest.TestCase):
    def test_welford_large_offset_avoids_catastrophic_cancellation(self) -> None:
        """TRAP-32: Welford single-pass stats stay exact under 1e9 base offset where naive E[x^2]-E[x]^2 fails."""
        base = 1e9
        rates = [base + 1.0, base + 2.0, base + 3.0, base + 4.0]
        dist, z_scores = RateFreshnessService.compute_welford_stats(rates)
        # True population variance of {1, 2, 3, 4} is 1.25, std = sqrt(1.25)
        self.assertAlmostEqual(dist.variance_rate, 1.25, places=6)
        self.assertAlmostEqual(dist.std_rate, math.sqrt(1.25), places=6)
        self.assertFalse(dist.zero_variance_guarded)
        self.assertAlmostEqual(z_scores[0], -1.5 / math.sqrt(1.25), places=5)
        self.assertAlmostEqual(z_scores[-1], 1.5 / math.sqrt(1.25), places=5)

    def test_welford_zero_variance_constant_prices_guarded(self) -> None:
        """TRAP-32: identical prices yield zero z-score and explicit zero_variance_guarded without NaN/ZeroDivision."""
        itinerary = _build_itinerary()
        offers = [
            _make_offer("O1", nightly_rate=500.0),
            _make_offer("O2", nightly_rate=500.0),
            _make_offer("O3", nightly_rate=500.0),
        ]
        batch = RateFreshnessService().filter_and_standardize(itinerary, offers=offers)
        self.assertTrue(batch.rate_distribution.zero_variance_guarded)
        self.assertEqual(batch.rate_distribution.std_rate, 0.0)
        for cand in batch.fresh_candidates:
            self.assertEqual(cand.rate_z_score, 0.0)
            self.assertTrue(cand.zero_variance_guarded)
            self.assertTrue(math.isfinite(cand.rate_z_score))

    def test_ttl_expiration_and_zero_inventory_filtered(self) -> None:
        itinerary = _build_itinerary(request_ts="2026-05-18T09:30:00Z")
        offers = [
            _make_offer("FRESH", observed_at="2026-05-18T09:29:00Z", available_rooms=4),
            _make_offer("EXPIRED", observed_at="2026-05-18T09:00:00Z", quote_ttl_sec=600, available_rooms=4),
            _make_offer("SOLDOUT", observed_at="2026-05-18T09:29:30Z", available_rooms=0),
        ]
        batch = RateFreshnessService().filter_and_standardize(itinerary, offers=offers)
        self.assertEqual([c.offer.offer_id for c in batch.fresh_candidates], ["FRESH"])
        drop_reasons = {d.offer_id: d.drop_reason for d in batch.dropped_offers}
        self.assertEqual(drop_reasons["EXPIRED"], "quote_ttl_expired")
        self.assertEqual(drop_reasons["SOLDOUT"], "insufficient_room_inventory")

    def test_half_open_validity_mismatch_drops_offer(self) -> None:
        """TRAP-23: offer valid [2026-05-20, 2026-05-22) misses last night of [2026-05-20, 2026-05-23)."""
        itinerary = _build_itinerary()
        offers = [
            _make_offer("COVERED", valid_from="2026-05-20", valid_until="2026-05-23"),
            _make_offer("SHORT", valid_from="2026-05-20", valid_until="2026-05-22"),
        ]
        batch = RateFreshnessService().filter_and_standardize(itinerary, offers=offers)
        self.assertEqual([c.offer.offer_id for c in batch.fresh_candidates], ["COVERED"])
        self.assertEqual(batch.dropped_offers[0].offer_id, "SHORT")
        self.assertEqual(batch.dropped_offers[0].drop_reason, "validity_window_does_not_cover_stay")

    def test_freshness_score_decays_monotonically_with_age(self) -> None:
        itinerary = _build_itinerary(request_ts="2026-05-18T09:30:00Z")
        offers = [
            _make_offer("AGE-30", observed_at="2026-05-18T09:29:30Z", available_rooms=5),
            _make_offer("AGE-300", observed_at="2026-05-18T09:25:00Z", available_rooms=5),
            _make_offer("AGE-720", observed_at="2026-05-18T09:18:00Z", available_rooms=5),
        ]
        batch = RateFreshnessService(half_life_sec=360.0).filter_and_standardize(itinerary, offers=offers)
        scores = {c.offer.offer_id: c.freshness_score for c in batch.fresh_candidates}
        self.assertGreater(scores["AGE-30"], scores["AGE-300"])
        self.assertGreater(scores["AGE-300"], scores["AGE-720"])

    def test_ledger_rate_revision_propagates_to_freshness_batch(self) -> None:
        ledger = StayLedger(":memory:")
        try:
            ledger.upsert_rate_snapshots(
                [
                    {
                        "offer_id": "O1",
                        "hotel_id": "H1",
                        "hotel_name": "Alpha",
                        "chain_group": "HuayuInn",
                        "district": "lujiazui",
                        "room_type": "business_king",
                        "tier": "comfort",
                        "nightly_rate": 560.0,
                        "available_rooms": 4,
                        "valid_from": "2026-05-20",
                        "valid_until": "2026-05-24",
                        "observed_at": "2026-05-18T09:29:00Z",
                        "quote_ttl_sec": 900,
                    }
                ],
                bump_revision=True,
            )
            svc = RateFreshnessService(ledger=ledger)
            b1 = svc.filter_and_standardize(_build_itinerary())
            self.assertEqual(b1.rate_revision, 1)
            self.assertEqual(len(b1.fresh_candidates), 1)

            # Bump inventory to sold out
            ledger.upsert_rate_snapshots(
                [
                    {
                        "offer_id": "O1",
                        "hotel_id": "H1",
                        "hotel_name": "Alpha",
                        "chain_group": "HuayuInn",
                        "district": "lujiazui",
                        "room_type": "business_king",
                        "tier": "comfort",
                        "nightly_rate": 560.0,
                        "available_rooms": 0,
                        "valid_from": "2026-05-20",
                        "valid_until": "2026-05-24",
                        "observed_at": "2026-05-18T09:29:30Z",
                        "quote_ttl_sec": 900,
                    }
                ],
                bump_revision=True,
            )
            b2 = svc.filter_and_standardize(_build_itinerary())
            self.assertEqual(b2.rate_revision, 2)
            self.assertEqual(len(b2.fresh_candidates), 0)
            self.assertEqual(len(b2.dropped_offers), 1)
        finally:
            ledger.close()


if __name__ == "__main__":
    unittest.main()
