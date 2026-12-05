"""Data contracts for corporate travel rule arbitration and largest-remainder slot allocation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hotel_offer_rank.district_spread.contracts import DiversifiedOffer


@dataclass(frozen=True)
class TravelPolicyRule:
    rule_id: str
    rule_type: str
    scope_type: str
    scope_value: str
    action: str
    priority: int
    cap_override: float | None = None
    reason: str = ""
    # 新签协议酒店冷启信号（规则发布载荷可携带签约时间/新签标记）
    newly_signed: bool = False
    signed_at: str | None = None

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "TravelPolicyRule":
        signed_at = raw.get("signed_at") or raw.get("agreement_signed_at") or raw.get("contract_signed_at")
        newly_signed = bool(
            raw.get("newly_signed")
            or raw.get("new_agreement")
            or raw.get("is_new_agreement")
            or raw.get("new_contract")
            or str(raw.get("rule_type", "")).lower()
            in {"new_agreement", "new_contract", "agreement_onboarding"}
        )
        return cls(
            rule_id=str(raw["rule_id"]),
            rule_type=str(raw["rule_type"]),
            scope_type=str(raw["scope_type"]),
            scope_value=str(raw["scope_value"]),
            action=str(raw["action"]),
            priority=int(raw["priority"]),
            cap_override=None if raw.get("cap_override") is None else float(raw["cap_override"]),
            reason=str(raw.get("reason", "")),
            newly_signed=newly_signed,
            signed_at=str(signed_at) if signed_at is not None else None,
        )


@dataclass(frozen=True)
class RuleDecision:
    offer_id: str
    hotel_id: str
    allowed: bool
    verdict: str
    winning_rule_id: str | None
    winning_priority: int
    effective_cap_cny: float
    matched_rule_ids: tuple[str, ...] = ()
    advisories: tuple[str, ...] = ()
    boost_applied: bool = False


@dataclass(frozen=True)
class AllocatedHotelSlot:
    slot_index: int
    tier_bucket: str
    backfilled: bool
    diversified: DiversifiedOffer
    decision: RuleDecision


@dataclass(frozen=True)
class PolicyCappingResult:
    request_id: str
    policy_version: str
    requested_total_slots: int
    target_tier_slots: dict[str, int]
    actual_tier_slots: dict[str, int]
    allocated_slots: tuple[AllocatedHotelSlot, ...]
    blocked_decisions: tuple[RuleDecision, ...]
    all_decisions: tuple[RuleDecision, ...]
