"""Unit tests for M4 calibration_head (TRAP-44 temperature scaling ECE reduction & OOD rejection)."""

from __future__ import annotations

import unittest

from hotel_offer_rank.booking_scorer import BookingScoreBatch, ScoredHotelOffer
from hotel_offer_rank.calibration_head import CalibrationConfig, CalibrationHeadService
from hotel_offer_rank.rate_freshness import FreshOfferCandidate, RawRoomOffer


def _make_scored_offer(
    offer_id: str,
    room_type: str = "business_king",
    nightly_rate: float = 550.0,
    rate_z: float = 0.2,
    cap_ratio: float = 0.89,
    raw_logit: float = 1.4,
    rrf_score: float = 0.015,
) -> ScoredHotelOffer:
    raw = RawRoomOffer(
        offer_id=offer_id,
        hotel_id=f"HTL-{offer_id}",
        hotel_name=f"Hotel {offer_id}",
        chain_group="HuayuInn",
        district="lujiazui",
        room_type=room_type,
        tier="comfort",
        nightly_rate=nightly_rate,
        available_rooms=4,
        valid_from="2026-05-20",
        valid_until="2026-05-23",
        observed_at="2026-05-18T09:28:00Z",
    )
    cand = FreshOfferCandidate(
        offer=raw,
        quote_age_sec=120.0,
        freshness_score=0.82,
        inventory_cushion=0.95,
        rate_z_score=rate_z,
        cap_ratio=cap_ratio,
        zero_variance_guarded=False,
    )
    return ScoredHotelOffer(
        candidate=cand,
        ips_debiased_conv=0.45,
        rate_value_score=0.70,
        relevance_score=0.78,
        channel_ranks={"ips_conversion": 1},
        rrf_score=rrf_score,
        raw_booking_logit=raw_logit,
    )


class TestCalibrationHead(unittest.TestCase):
    def test_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        """TRAP-44: fitting temperature scaling on overconfident booking logits strictly lowers ECE and NLL."""
        validation_pairs = [
            (4.5, 1), (4.2, 1), (3.8, 0), (3.5, 1), (3.2, 0), (2.9, 1),
            (2.6, 0), (2.2, 1), (-2.2, 0), (-2.6, 1), (-3.2, 0), (-4.0, 0),
        ]
        svc = CalibrationHeadService()
        report = svc.fit_temperature(validation_pairs, num_bins=6)
        self.assertGreater(report.temperature, 1.0)
        self.assertLess(report.ece_after, report.ece_before)
        self.assertLess(report.nll_after, report.nll_before)

    def test_ood_unknown_room_type_explicitly_rejected(self) -> None:
        """TRAP-44: unseen room taxonomy triggers explicit ood_rejected=True and zero calibrated prob."""
        score_batch = BookingScoreBatch(
            request_id="REQ-CAL-1",
            rate_revision=1,
            rrf_k=60,
            scored_offers=(
                _make_scored_offer("NORM-1", room_type="business_king", raw_logit=1.2),
                _make_scored_offer("OOD-ROOM", room_type="helipad_royal_villa", raw_logit=2.8),
            ),
        )
        cal_batch = CalibrationHeadService().calibrate_batch(score_batch)
        self.assertEqual([o.scored.candidate.offer.offer_id for o in cal_batch.eligible_offers], ["NORM-1"])
        self.assertEqual(len(cal_batch.ood_rejected_offers), 1)
        ood = cal_batch.ood_rejected_offers[0]
        self.assertTrue(ood.ood_rejected)
        self.assertEqual(ood.calibrated_prob, 0.0)
        self.assertTrue(any(r.startswith("unknown_room_type:") for r in ood.ood_reasons))

    def test_ood_extreme_nightly_rate_multiplier_and_zscore_rejected(self) -> None:
        """TRAP-44: extreme price outlier (high cap ratio / z-score) triggers OOD rejection."""
        score_batch = BookingScoreBatch(
            request_id="REQ-CAL-2",
            rate_revision=1,
            rrf_k=60,
            scored_offers=(
                _make_scored_offer("OK-1", nightly_rate=580.0, rate_z=0.3, cap_ratio=0.94),
                _make_scored_offer("OOD-PRICE", nightly_rate=9600.0, rate_z=4.9, cap_ratio=15.5),
            ),
        )
        cal_batch = CalibrationHeadService().calibrate_batch(score_batch)
        self.assertEqual(len(cal_batch.eligible_offers), 1)
        self.assertEqual(len(cal_batch.ood_rejected_offers), 1)
        reasons = cal_batch.ood_rejected_offers[0].ood_reasons
        self.assertTrue(any("extreme_rate_zscore" in r for r in reasons))
        self.assertTrue(any("extreme_cap_multiplier" in r for r in reasons))

    def test_ood_extreme_or_nan_logit_explicitly_rejected(self) -> None:
        """TRAP-44: non-finite or out-of-range logits are safely marked OOD rejected."""
        score_batch = BookingScoreBatch(
            request_id="REQ-CAL-3",
            rate_revision=1,
            rrf_k=60,
            scored_offers=(
                _make_scored_offer("BAD-NAN", raw_logit=float("nan")),
                _make_scored_offer("BAD-HUGE", raw_logit=25.0),
            ),
        )
        cal_batch = CalibrationHeadService().calibrate_batch(score_batch)
        self.assertEqual(len(cal_batch.eligible_offers), 0)
        self.assertEqual(len(cal_batch.ood_rejected_offers), 2)
        for item in cal_batch.ood_rejected_offers:
            self.assertIn("logit_out_of_bounds", item.ood_reasons)

    def test_calibrated_probabilities_remain_strictly_bounded(self) -> None:
        score_batch = BookingScoreBatch(
            request_id="REQ-CAL-4",
            rate_revision=1,
            rrf_k=60,
            scored_offers=(
                _make_scored_offer("LO", raw_logit=-5.0),
                _make_scored_offer("MID", raw_logit=0.0),
                _make_scored_offer("HI", raw_logit=5.0),
            ),
        )
        cal = CalibrationHeadService(CalibrationConfig(temperature=2.0)).calibrate_batch(score_batch)
        probs = [o.calibrated_prob for o in cal.eligible_offers]
        self.assertTrue(all(0.0 < p < 1.0 for p in probs))
        self.assertEqual(probs, sorted(probs, reverse=True))

    def test_in_distribution_offers_sorted_by_calibrated_prob(self) -> None:
        score_batch = BookingScoreBatch(
            request_id="REQ-CAL-5",
            rate_revision=1,
            rrf_k=60,
            scored_offers=(
                _make_scored_offer("A", raw_logit=0.5, rrf_score=0.014),
                _make_scored_offer("B", raw_logit=2.1, rrf_score=0.016),
                _make_scored_offer("C", raw_logit=1.3, rrf_score=0.015),
            ),
        )
        cal = CalibrationHeadService().calibrate_batch(score_batch)
        self.assertEqual(
            [o.scored.candidate.offer.offer_id for o in cal.eligible_offers],
            ["B", "C", "A"],
        )


if __name__ == "__main__":
    unittest.main()
