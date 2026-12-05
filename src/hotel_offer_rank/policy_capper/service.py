"""Service entry point for M6 corporate travel rule arbitration and conserved tier slot allocation."""

from __future__ import annotations

from typing import Iterable

from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.district_spread.contracts import DistrictSpreadResult
from hotel_offer_rank.itinerary_norm.contracts import NormalizedItinerary
from hotel_offer_rank.policy_capper.cap_arbitrator import (
    apportion_tier_slots_largest_remainder,
    arbitrate_offer_rules,
    select_slots_with_tier_quotas,
)
from hotel_offer_rank.policy_capper.contracts import (
    PolicyCappingResult,
    RuleDecision,
    TravelPolicyRule,
)

DEFAULT_TIER_WEIGHTS: dict[str, float] = {
    "economy": 3.0,
    "comfort": 5.0,
    "upscale": 2.0,
}


class PolicyCapperService:
    """Applies corporate travel policy rules and allocates tier recommendation slots."""

    def __init__(self, ledger: StayLedger | None = None) -> None:
        self._ledger = ledger

    def enforce_and_allocate(
        self,
        itinerary: NormalizedItinerary,
        spread_result: DistrictSpreadResult,
        rules_override: Iterable[TravelPolicyRule] | None = None,
        tier_weights_override: dict[str, float] | None = None,
        policy_version_override: str | None = None,
    ) -> PolicyCappingResult:
        policy_version = policy_version_override or itinerary.diagnostic.policy_version
        tier_weights = dict(tier_weights_override) if tier_weights_override is not None else None
        rules_list: list[TravelPolicyRule] | None = (
            list(rules_override) if rules_override is not None else None
        )

        if self._ledger is not None and (rules_list is None or tier_weights is None):
            active = self._ledger.get_active_policy()
            if active is not None:
                version_row, rule_rows = active
                policy_version = policy_version_override or version_row.version_id
                if tier_weights is None:
                    tier_weights = dict(version_row.tier_slot_weights)
                if rules_list is None:
                    rules_list = [
                        TravelPolicyRule(
                            rule_id=r.rule_id,
                            rule_type=r.rule_type,
                            scope_type=r.scope_type,
                            scope_value=r.scope_value,
                            action=r.action,
                            priority=r.priority,
                            cap_override=r.cap_override,
                            reason=r.reason,
                        )
                        for r in rule_rows
                    ]

        resolved_weights = tier_weights if tier_weights is not None else dict(DEFAULT_TIER_WEIGHTS)
        resolved_rules = rules_list if rules_list is not None else []

        decisions_by_offer: dict[str, RuleDecision] = {}
        all_decisions: list[RuleDecision] = []
        blocked: list[RuleDecision] = []

        for item in spread_result.ranked_offers:
            dec = arbitrate_offer_rules(
                item=item,
                grade_cap_cny=itinerary.grade_cap_cny,
                rules=resolved_rules,
            )
            decisions_by_offer[dec.offer_id] = dec
            all_decisions.append(dec)
            if not dec.allowed:
                blocked.append(dec)

        requested_slots = itinerary.request.requested_slots
        target_quotas = apportion_tier_slots_largest_remainder(
            total_slots=requested_slots,
            tier_weights=resolved_weights,
        )
        allocated, actual_counts = select_slots_with_tier_quotas(
            diversified_offers=spread_result.ranked_offers,
            decisions_by_offer=decisions_by_offer,
            target_tier_slots=target_quotas,
            requested_total_slots=requested_slots,
        )

        blocked.sort(key=lambda d: d.offer_id)
        return PolicyCappingResult(
            request_id=itinerary.request.request_id,
            policy_version=policy_version,
            requested_total_slots=requested_slots,
            target_tier_slots=target_quotas,
            actual_tier_slots=actual_counts,
            allocated_slots=tuple(allocated),
            blocked_decisions=tuple(blocked),
            all_decisions=tuple(all_decisions),
        )

    @staticmethod
    def apportion_slots(total_slots: int, tier_weights: dict[str, float]) -> dict[str, int]:
        return apportion_tier_slots_largest_remainder(total_slots, tier_weights)
