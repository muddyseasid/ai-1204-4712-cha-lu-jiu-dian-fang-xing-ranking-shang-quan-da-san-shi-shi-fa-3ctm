"""Public facade for M6 corporate travel rule arbitration and tier slot apportionment."""

from hotel_offer_rank.policy_capper.contracts import (
    AllocatedHotelSlot,
    PolicyCappingResult,
    RuleDecision,
    TravelPolicyRule,
)
from hotel_offer_rank.policy_capper.service import PolicyCapperService

__all__ = [
    "AllocatedHotelSlot",
    "PolicyCapperService",
    "PolicyCappingResult",
    "RuleDecision",
    "TravelPolicyRule",
]
