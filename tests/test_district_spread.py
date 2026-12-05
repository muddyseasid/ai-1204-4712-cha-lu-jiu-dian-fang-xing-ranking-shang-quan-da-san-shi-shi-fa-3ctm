"""Unit tests for M5 district_spread sliding-window MMR diversity re-ranking."""

from __future__ import annotations

import unittest

from hotel_offer_rank.booking_scorer import ScoredHotelOffer
from hotel_offer_rank.calibration_head import CalibratedOffer, CalibrationBatch
from hotel_offer_rank.district_spread import DistrictSpreadService, SpreadConfig
from hotel_offer_rank.rate_freshness import FreshOfferCandidate, RawRoomOffer


def _cal_offer(
    offer_id: str,
    chain_group: str,
    district: str,
    tier: str = "comfort",
    calibrated_prob: float = 0.70,
    commission_rate: float = 0.12,
    ood_rejected: bool = False,
) -> CalibratedOffer:
    raw = RawRoomOffer(
        offer_id=offer_id,
        hotel_id=f"HTL-{offer_id}",
        hotel_name=f"Hotel {offer_id}",
        chain_group=chain_group,
        district=district,
        room_type="business_king",
        tier=tier,
        nightly_rate=550.0,
        available_rooms=5,
        valid_from="2026-05-20",
        valid_until="2026-05-23",
        observed_at="2026-05-18T09:28:00Z",
        commission_rate=commission_rate,
    )
    cand = FreshOfferCandidate(
        offer=raw,
        quote_age_sec=120.0,
        freshness_score=0.85,
        inventory_cushion=0.95,
        rate_z_score=0.0,
        cap_ratio=0.88,
        zero_variance_guarded=False,
    )
    scored = ScoredHotelOffer(
        candidate=cand,
        ips_debiased_conv=0.5,
        rate_value_score=0.7,
        relevance_score=0.8,
        rrf_score=0.015,
        raw_booking_logit=1.1,
    )
    return CalibratedOffer(
        scored=scored,
        uncalibrated_prob=calibrated_prob,
        calibrated_prob=0.0 if ood_rejected else calibrated_prob,
        temperature_used=1.5,
        ood_rejected=ood_rejected,
        ood_reasons=("unknown_room_type:x",) if ood_rejected else (),
    )


class TestDistrictSpread(unittest.TestCase):
    def test_mmr_breaks_same_chain_high_commission_flooding(self) -> None:
        batch = CalibrationBatch(
            request_id="REQ-SPR-1",
            temperature_used=1.5,
            eligible_offers=(
                _cal_offer("XC-1", "XingchenGroup", "lujiazui", calibrated_prob=0.82, commission_rate=0.22),
                _cal_offer("XC-2", "XingchenGroup", "lujiazui", calibrated_prob=0.81, commission_rate=0.22),
                _cal_offer("XC-3", "XingchenGroup", "lujiazui", calibrated_prob=0.80, commission_rate=0.22),
                _cal_offer("HY-1", "HuayuInn", "zhangjiang", calibrated_prob=0.77, commission_rate=0.10),
                _cal_offer("JH-1", "JinhaiHotels", "jingan", calibrated_prob=0.75, commission_rate=0.10),
            ),
            ood_rejected_offers=(),
        )
        cfg = SpreadConfig(lambda_rel=0.65, window_size=3, max_chain_in_window=1, max_district_in_window=2)
        res = DistrictSpreadService(cfg).spread(batch)
        top3_chains = [o.calibrated.scored.candidate.offer.chain_group for o in res.ranked_offers[:3]]
        self.assertEqual(len(set(top3_chains)), 3)
        self.assertLessEqual(res.metrics.max_consecutive_chain, 2)

    def test_window_caps_spread_districts_across_top_slots(self) -> None:
        batch = CalibrationBatch(
            request_id="REQ-SPR-2",
            temperature_used=1.5,
            eligible_offers=(
                _cal_offer("L1", "ChainA", "lujiazui", calibrated_prob=0.85),
                _cal_offer("L2", "ChainB", "lujiazui", calibrated_prob=0.84),
                _cal_offer("L3", "ChainC", "lujiazui", calibrated_prob=0.83),
                _cal_offer("Z1", "ChainD", "zhangjiang", calibrated_prob=0.79),
                _cal_offer("J1", "ChainE", "jingan", calibrated_prob=0.78),
            ),
            ood_rejected_offers=(),
        )
        cfg = SpreadConfig(lambda_rel=0.65, window_size=3, max_chain_in_window=2, max_district_in_window=1)
        res = DistrictSpreadService(cfg).spread(batch)
        top3_districts = [o.calibrated.scored.candidate.offer.district for o in res.ranked_offers[:3]]
        self.assertEqual(len(set(top3_districts)), 3)

    def test_sparse_single_chain_inventory_relaxes_gracefully(self) -> None:
        batch = CalibrationBatch(
            request_id="REQ-SPR-3",
            temperature_used=1.5,
            eligible_offers=(
                _cal_offer("S1", "OnlyChain", "lujiazui", calibrated_prob=0.75),
                _cal_offer("S2", "OnlyChain", "lujiazui", calibrated_prob=0.72),
                _cal_offer("S3", "OnlyChain", "lujiazui", calibrated_prob=0.70),
            ),
            ood_rejected_offers=(),
        )
        cfg = SpreadConfig(window_size=3, max_chain_in_window=1, max_district_in_window=1)
        res = DistrictSpreadService(cfg).spread(batch)
        self.assertEqual(len(res.ranked_offers), 3)
        self.assertGreater(res.metrics.relaxed_slots, 0)

    def test_ood_rejected_offers_excluded_from_spread_output(self) -> None:
        batch = CalibrationBatch(
            request_id="REQ-SPR-4",
            temperature_used=1.5,
            eligible_offers=(
                _cal_offer("VALID", "HuayuInn", "lujiazui", calibrated_prob=0.72, ood_rejected=False),
                _cal_offer("SNEAKY-OOD", "Mystery", "jingan", calibrated_prob=0.99, ood_rejected=True),
            ),
            ood_rejected_offers=(),
        )
        res = DistrictSpreadService().spread(batch)
        self.assertEqual([o.calibrated.scored.candidate.offer.offer_id for o in res.ranked_offers], ["VALID"])

    def test_diversity_metrics_compute_entropy_and_streak(self) -> None:
        batch = CalibrationBatch(
            request_id="REQ-SPR-5",
            temperature_used=1.5,
            eligible_offers=(
                _cal_offer("A", "C1", "lujiazui", calibrated_prob=0.80),
                _cal_offer("B", "C2", "zhangjiang", calibrated_prob=0.78),
                _cal_offer("C", "C3", "jingan", calibrated_prob=0.76),
                _cal_offer("D", "C4", "xujiahui", calibrated_prob=0.74),
            ),
            ood_rejected_offers=(),
        )
        svc = DistrictSpreadService()
        res = svc.spread(batch)
        summary = svc.summarize_diversity(res)
        self.assertEqual(summary["distinct_chains"], 4)
        self.assertEqual(summary["distinct_districts"], 4)
        self.assertAlmostEqual(summary["district_entropy"], 2.0, places=5)
        self.assertEqual(summary["max_consecutive_chain"], 1)


if __name__ == "__main__":
    unittest.main()
