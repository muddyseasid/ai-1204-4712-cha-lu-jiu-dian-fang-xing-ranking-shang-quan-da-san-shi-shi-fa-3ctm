"""Public facade for M2 real-time room availability decay and Welford rate standardization."""

from hotel_offer_rank.rate_freshness.contracts import (
    LateRateEvent,
    FreshOfferCandidate,
    PriceBackfill,
    RateFreshnessBatch,
    RawRoomOffer,
    StaleOfferDrop,
    WelfordRateDistribution,
)
from hotel_offer_rank.rate_freshness.monotonic import resolve_inline_offer_state
from hotel_offer_rank.rate_freshness.service import RateFreshnessService

__all__ = [
    "FreshOfferCandidate",
    "LateRateEvent",
    "PriceBackfill",
    "RateFreshnessBatch",
    "RateFreshnessService",
    "RawRoomOffer",
    "StaleOfferDrop",
    "WelfordRateDistribution",
    "resolve_inline_offer_state",
]
