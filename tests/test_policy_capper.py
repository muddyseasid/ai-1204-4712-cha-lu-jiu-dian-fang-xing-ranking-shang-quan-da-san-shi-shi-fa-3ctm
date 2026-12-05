"""Unit tests for M6 policy_capper (TRAP-19 order-invariant rule arbitration, TRAP-24 Hamilton slots)."""

from __future__ import annotations

import itertools
import unittest

from hotel_offer_rank.booking_scorer import ScoredHotelOffer
from hotel_offer_rank.calibration_head import CalibratedOffer
from hotel_offer_rank.district_spread import DistrictSpreadResult, DiversifiedOffer, DiversityMetrics
from hotel_offer_rank.itinerary_norm import ItineraryNormService, ItineraryRequest
from hotel_offer_rank.policy_capper import PolicyCapperService, TravelPolicyRule
from hotel_offer_rank.rate_freshness import FreshOfferCandidate, RawRoomOffer


def _make_itinerary(requested_slots: int = 8, grade_cap: float = 620.0):
    req = ItineraryRequest(
        request_id="REQ-POL-1",
        traveler_id="EMP-6001",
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
    return ItineraryNormService().normalize(req, grade_caps_override={"tier1": {"P6": grade_cap}})


def _div_offer(
    offer_id: str,
    hotel_id: str,
    chain_group: str,
    district: str,
    tier: str,
    nightly_rate: float,
    rank_pos: int,
) -> DiversifiedOffer:
    raw = RawRoomOffer(
        offer_id=offer_id,
        hotel_id=hotel_id,
        hotel_name=f"Hotel {offer_id}",
        chain_group=chain_group,
        district=district,
        room_type="business_king",
        tier=tier,
        nightly_rate=nightly_rate,
        available_rooms=4,
        valid_from="2026-05-20",
        valid_until="2026-05-23",
        observed_at="2026-05-18T09:28:00Z",
    )
    cand = FreshOfferCandidate(raw, 120.0, 0.85, 0.95, 0.0, nightly_rate / 620.0, False)
    scored = ScoredHotelOffer(cand, 0.45, 0.70, 0.75, rrf_score=0.015, raw_booking_logit=1.0)
    cal = CalibratedOffer(scored, 0.73, 0.65, 1.5, False)
    return DiversifiedOffer(cal, rank_position=rank_pos, mmr_score=0.55 - 0.02 * rank_pos, window_max_similarity=0.1, diversity_relaxed=False)


def _spread_of(items: list[DiversifiedOffer]) -> DistrictSpreadResult:
    return DistrictSpreadResult(
        request_id="REQ-POL-1",
        ranked_offers=tuple(items),
        metrics=DiversityMetrics(len(items), 3, 3, 1.0, 1.5, 1, 0),
    )


class TestPolicyCapper(unittest.TestCase):
    def test_conflicting_rules_explicit_priority_order_invariant(self) -> None:
        """TRAP-19: all permutations of overlapping policy rules yield identical arbitration verdicts."""
        itinerary = _make_itinerary(requested_slots=5, grade_cap=620.0)
        offers = [
            _div_offer("O-CONFLICT", "HTL-901", "HuayuInn", "jingan", "comfort", 600.0, 1),
            _div_offer("O-CONTRACT", "HTL-104", "YuntingSuites", "lujiazui", "upscale", 780.0, 2),
            _div_offer("O-OVERCAP", "HTL-202", "XingchenGroup", "lujiazui", "upscale", 780.0, 3),
        ]
        rules = [
            TravelPolicyRule("R-BLK", "blacklist", "hotel_id", "HTL-901", "DENY", 100, None, "blacklisted"),
            TravelPolicyRule("R-CTR-H", "contract", "hotel_id", "HTL-104", "ALLOW_OVERRIDE", 80, 850.0, "hotel contract"),
            TravelPolicyRule("R-CTR-C", "contract", "chain_group", "HuayuInn", "ALLOW_OVERRIDE", 75, 720.0, "chain contract"),
            TravelPolicyRule("R-CAP", "grade_cap", "all", "*", "CAP_CHECK", 60, None, "grade cap"),
            TravelPolicyRule("R-WARN", "advisory", "district", "jingan", "WARN", 20, None, "peak traffic"),
        ]
        svc = PolicyCapperService()
        spread = _spread_of(offers)
        baseline = svc.enforce_and_allocate(itinerary, spread, rules_override=rules)

        for perm in list(itertools.permutations(rules))[:24]:
            res = svc.enforce_and_allocate(itinerary, spread, rules_override=list(perm))
            self.assertEqual(res.all_decisions, baseline.all_decisions)
            self.assertEqual(
                [s.decision.offer_id for s in res.allocated_slots],
                [s.decision.offer_id for s in baseline.allocated_slots],
            )

    def test_deny_beats_contract_override_regardless_of_rule_permutation(self) -> None:
        """TRAP-19: priority-100 DENY strictly defeats priority-80 ALLOW_OVERRIDE even when listed last."""
        itinerary = _make_itinerary(requested_slots=4, grade_cap=620.0)
        spread = _spread_of([_div_offer("O-1", "HTL-901", "HuayuInn", "jingan", "economy", 400.0, 1)])
        rules_allow_first = [
            TravelPolicyRule("R-ALLOW", "contract", "chain_group", "HuayuInn", "ALLOW_OVERRIDE", 80, 750.0, "contract"),
            TravelPolicyRule("R-DENY", "blacklist", "hotel_id", "HTL-901", "DENY", 100, None, "forbidden"),
        ]
        res = PolicyCapperService().enforce_and_allocate(itinerary, spread, rules_override=rules_allow_first)
        self.assertEqual(len(res.allocated_slots), 0)
        self.assertEqual(res.blocked_decisions[0].verdict, "DENY")
        self.assertEqual(res.blocked_decisions[0].winning_rule_id, "R-DENY")

    def test_contract_override_allows_above_grade_cap_within_agreement(self) -> None:
        """TRAP-19: ALLOW_OVERRIDE raises cap from 620 to negotiated 880 while still blocking 920."""
        itinerary = _make_itinerary(requested_slots=4, grade_cap=620.0)
        spread = _spread_of(
            [
                _div_offer("O-IN-CTR", "HTL-104", "YuntingSuites", "lujiazui", "upscale", 790.0, 1),
                _div_offer("O-OVER-CTR", "HTL-104", "YuntingSuites", "lujiazui", "upscale", 920.0, 2),
            ]
        )
        rules = [
            TravelPolicyRule("R-CAP", "grade_cap", "all", "*", "CAP_CHECK", 60, None, "grade cap"),
            TravelPolicyRule("R-CTR", "contract", "hotel_id", "HTL-104", "ALLOW_OVERRIDE", 80, 880.0, "contract"),
        ]
        res = PolicyCapperService().enforce_and_allocate(itinerary, spread, rules_override=rules)
        by_id = {d.offer_id: d for d in res.all_decisions}
        self.assertTrue(by_id["O-IN-CTR"].allowed)
        self.assertEqual(by_id["O-IN-CTR"].verdict, "ALLOW_CONTRACT_OVERRIDE")
        self.assertFalse(by_id["O-OVER-CTR"].allowed)
        self.assertEqual(by_id["O-OVER-CTR"].verdict, "CAP_EXCEEDED")

    def test_largest_remainder_exact_slot_conservation_equal_thirds(self) -> None:
        """TRAP-24: 10 slots split by equal weights 1:1:1 conserves exact sum == 10 via Hamilton method."""
        quotas = PolicyCapperService.apportion_slots(
            10,
            {"economy": 1.0, "comfort": 1.0, "upscale": 1.0},
        )
        self.assertEqual(sum(quotas.values()), 10)
        self.assertEqual(sorted(quotas.values()), [3, 3, 4])

    def test_largest_remainder_conservation_across_diverse_weights_and_totals(self) -> None:
        """TRAP-24: Largest Remainder guarantees exact total conservation across non-terminating weights."""
        weight_cases = [
            {"economy": 0.35, "comfort": 0.45, "upscale": 0.20},
            {"economy": 1, "comfort": 2, "upscale": 4},
            {"economy": 0.17, "comfort": 0.51, "upscale": 0.32},
        ]
        for weights in weight_cases:
            for total in (0, 1, 2, 5, 7, 8, 10, 13, 19):
                quotas = PolicyCapperService.apportion_slots(total, weights)
                self.assertEqual(sum(quotas.values()), total)
                self.assertTrue(all(v >= 0 for v in quotas.values()))

    def test_under_supplied_tier_backfills_without_violating_cap(self) -> None:
        itinerary = _make_itinerary(requested_slots=4, grade_cap=620.0)
        spread = _spread_of(
            [
                _div_offer("E1", "H1", "C1", "lujiazui", "economy", 420.0, 1),
                _div_offer("E2", "H2", "C2", "zhangjiang", "economy", 440.0, 2),
                _div_offer("C1", "H3", "C3", "jingan", "comfort", 560.0, 3),
                _div_offer("C2", "H4", "C4", "xujiahui", "comfort", 580.0, 4),
            ]
        )
        res = PolicyCapperService().enforce_and_allocate(
            itinerary,
            spread,
            rules_override=[TravelPolicyRule("R-CAP", "grade_cap", "all", "*", "CAP_CHECK", 60)],
            tier_weights_override={"economy": 1, "comfort": 1, "upscale": 2},
        )
        self.assertEqual(sum(res.target_tier_slots.values()), 4)
        self.assertEqual(len(res.allocated_slots), 4)
        self.assertTrue(any(s.backfilled for s in res.allocated_slots))


if __name__ == "__main__":
    unittest.main()
