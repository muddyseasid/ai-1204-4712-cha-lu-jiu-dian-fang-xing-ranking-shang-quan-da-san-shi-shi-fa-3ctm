"""Order-invariant policy rule arbitration (TRAP-19) and Hamilton slot apportionment (TRAP-24)."""

from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from typing import Iterable, Sequence

from hotel_offer_rank.district_spread.contracts import DiversifiedOffer
from hotel_offer_rank.policy_capper.contracts import (
    AllocatedHotelSlot,
    RuleDecision,
    TravelPolicyRule,
)

ACTION_PRECEDENCE: dict[str, int] = {
    "DENY": 0,
    "ALLOW_OVERRIDE": 1,
    "CAP_CHECK": 2,
    "BOOST": 3,
    "WARN": 4,
}

GOVERNING_ACTIONS = frozenset({"DENY", "ALLOW_OVERRIDE", "CAP_CHECK"})
CANONICAL_TIER_ORDER = ("economy", "comfort", "upscale")


def rule_matches_offer(rule: TravelPolicyRule, item: DiversifiedOffer) -> bool:
    offer = item.calibrated.scored.candidate.offer
    scope = rule.scope_type.lower()
    target = rule.scope_value
    if scope == "all" or target == "*":
        return True
    if scope == "hotel_id":
        return offer.hotel_id == target
    if scope == "chain_group":
        return offer.chain_group == target
    if scope == "district":
        return offer.district == target
    if scope == "tier":
        return offer.tier == target
    if scope == "room_type":
        return offer.room_type == target
    return False


def arbitrate_offer_rules(
    item: DiversifiedOffer,
    grade_cap_cny: float,
    rules: Iterable[TravelPolicyRule],
) -> RuleDecision:
    """Resolve conflicting travel policy rules via explicit priority, independent of rule order (TRAP-19)."""
    offer = item.calibrated.scored.candidate.offer
    matched = [r for r in rules if rule_matches_offer(r, item)]
    matched.sort(
        key=lambda r: (
            -r.priority,
            ACTION_PRECEDENCE.get(r.action.upper(), 99),
            r.rule_id,
        )
    )

    matched_ids = tuple(r.rule_id for r in matched)
    advisories = tuple(
        f"{r.rule_id}:{r.reason}" for r in matched if r.action.upper() == "WARN"
    )
    boost_applied = any(r.action.upper() == "BOOST" for r in matched)

    governing = [r for r in matched if r.action.upper() in GOVERNING_ACTIONS]
    if not governing:
        allowed = offer.nightly_rate <= grade_cap_cny
        return RuleDecision(
            offer_id=offer.offer_id,
            hotel_id=offer.hotel_id,
            allowed=allowed,
            verdict="ALLOW" if allowed else "CAP_EXCEEDED",
            winning_rule_id=None,
            winning_priority=0,
            effective_cap_cny=round(grade_cap_cny, 2),
            matched_rule_ids=matched_ids,
            advisories=advisories,
            boost_applied=boost_applied,
        )

    winner = governing[0]
    action = winner.action.upper()

    if action == "DENY":
        return RuleDecision(
            offer_id=offer.offer_id,
            hotel_id=offer.hotel_id,
            allowed=False,
            verdict="DENY",
            winning_rule_id=winner.rule_id,
            winning_priority=winner.priority,
            effective_cap_cny=round(grade_cap_cny, 2),
            matched_rule_ids=matched_ids,
            advisories=advisories,
            boost_applied=False,
        )

    if action == "ALLOW_OVERRIDE":
        eff_cap = max(grade_cap_cny, winner.cap_override) if winner.cap_override is not None else grade_cap_cny
        allowed = offer.nightly_rate <= eff_cap
        return RuleDecision(
            offer_id=offer.offer_id,
            hotel_id=offer.hotel_id,
            allowed=allowed,
            verdict="ALLOW_CONTRACT_OVERRIDE" if allowed else "CAP_EXCEEDED",
            winning_rule_id=winner.rule_id,
            winning_priority=winner.priority,
            effective_cap_cny=round(eff_cap, 2),
            matched_rule_ids=matched_ids,
            advisories=advisories,
            boost_applied=boost_applied,
        )

    # action == "CAP_CHECK"
    eff_cap = winner.cap_override if winner.cap_override is not None else grade_cap_cny
    allowed = offer.nightly_rate <= eff_cap
    return RuleDecision(
        offer_id=offer.offer_id,
        hotel_id=offer.hotel_id,
        allowed=allowed,
        verdict="ALLOW_WITHIN_CAP" if allowed else "CAP_EXCEEDED",
        winning_rule_id=winner.rule_id,
        winning_priority=winner.priority,
        effective_cap_cny=round(eff_cap, 2),
        matched_rule_ids=matched_ids,
        advisories=advisories,
        boost_applied=boost_applied,
    )


def apportion_tier_slots_largest_remainder(
    total_slots: int,
    tier_weights: dict[str, float],
) -> dict[str, int]:
    """Allocate integer tier slots using exact Largest Remainder (Hamilton) method (TRAP-24).

    Guarantees sum(result.values()) == max(0, total_slots) with deterministic tie-breaking.
    """
    slots = max(0, int(total_slots))
    positive_tiers = {
        str(tier): Fraction(str(weight))
        for tier, weight in tier_weights.items()
        if float(weight) > 0.0
    }
    if not positive_tiers:
        positive_tiers = {tier: Fraction(1) for tier in CANONICAL_TIER_ORDER}

    if slots == 0:
        return {tier: 0 for tier in positive_tiers}

    total_weight = sum(positive_tiers.values())
    floors: dict[str, int] = {}
    remainders: list[tuple[Fraction, int, str]] = []

    for tier, weight in positive_tiers.items():
        exact_quota = Fraction(slots) * weight / total_weight
        floor_val = int(exact_quota)
        rem_val = exact_quota - floor_val
        floors[tier] = floor_val
        tier_rank = CANONICAL_TIER_ORDER.index(tier) if tier in CANONICAL_TIER_ORDER else 99
        remainders.append((rem_val, -tier_rank, tier))

    remaining = slots - sum(floors.values())
    # Sort descending by fractional remainder, then canonical tier order ascending, then tier name
    remainders.sort(key=lambda item: (-item[0], -item[1], item[2]))
    for idx in range(remaining):
        chosen_tier = remainders[idx % len(remainders)][2]
        floors[chosen_tier] += 1

    ordered_keys = sorted(
        floors.keys(),
        key=lambda t: (CANONICAL_TIER_ORDER.index(t) if t in CANONICAL_TIER_ORDER else 99, t),
    )
    return {tier: floors[tier] for tier in ordered_keys}


def select_slots_with_tier_quotas(
    diversified_offers: Sequence[DiversifiedOffer],
    decisions_by_offer: dict[str, RuleDecision],
    target_tier_slots: dict[str, int],
    requested_total_slots: int,
) -> tuple[list[AllocatedHotelSlot], dict[str, int]]:
    """Fill final recommendation slate honoring tier quotas with deterministic backfill."""
    eligible: list[tuple[DiversifiedOffer, RuleDecision]] = []
    for item in diversified_offers:
        oid = item.calibrated.scored.candidate.offer.offer_id
        dec = decisions_by_offer[oid]
        if dec.allowed:
            eligible.append((item, dec))

    # Preferred vendor boost yields small deterministic lift inside same tier without breaking diversity
    eligible.sort(
        key=lambda pair: (
            pair[0].rank_position - (0.35 if pair[1].boost_applied else 0.0),
            pair[0].calibrated.scored.candidate.offer.offer_id,
        )
    )

    by_tier: dict[str, list[tuple[DiversifiedOffer, RuleDecision]]] = defaultdict(list)
    for pair in eligible:
        tier = pair[0].calibrated.scored.candidate.offer.tier
        by_tier[tier].append(pair)

    picked_ids: set[str] = set()
    chosen_entries: list[tuple[DiversifiedOffer, RuleDecision, bool]] = []

    for tier, quota in target_tier_slots.items():
        bucket = by_tier.get(tier, [])
        taken = 0
        for item, dec in bucket:
            if taken >= quota:
                break
            oid = item.calibrated.scored.candidate.offer.offer_id
            if oid in picked_ids:
                continue
            picked_ids.add(oid)
            chosen_entries.append((item, dec, False))
            taken += 1

    # Backfill remaining open slots from unpicked allowed offers if a tier was under-supplied
    max_total = max(0, int(requested_total_slots))
    if len(chosen_entries) < max_total:
        for item, dec in eligible:
            if len(chosen_entries) >= max_total:
                break
            oid = item.calibrated.scored.candidate.offer.offer_id
            if oid in picked_ids:
                continue
            picked_ids.add(oid)
            chosen_entries.append((item, dec, True))

    chosen_entries.sort(
        key=lambda entry: (
            entry[0].rank_position - (0.35 if entry[1].boost_applied else 0.0),
            entry[0].calibrated.scored.candidate.offer.offer_id,
        )
    )

    actual_counts: dict[str, int] = {tier: 0 for tier in target_tier_slots}
    slots: list[AllocatedHotelSlot] = []
    for idx, (item, dec, backfilled) in enumerate(chosen_entries, start=1):
        tier = item.calibrated.scored.candidate.offer.tier
        actual_counts[tier] = actual_counts.get(tier, 0) + 1
        slots.append(
            AllocatedHotelSlot(
                slot_index=idx,
                tier_bucket=tier,
                backfilled=backfilled,
                diversified=item,
                decision=dec,
            )
        )
    return slots, actual_counts
