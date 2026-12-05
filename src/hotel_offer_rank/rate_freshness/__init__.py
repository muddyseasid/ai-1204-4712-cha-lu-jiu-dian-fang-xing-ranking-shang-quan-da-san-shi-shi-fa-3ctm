"""Public facade for M2 real-time room availability decay and Welford rate standardization."""

from hotel_offer_rank.rate_freshness.contracts import (
    FreshOfferCandidate,
    RateFreshnessBatch,
    RawRoomOffer,
    StaleOfferDrop,
    WelfordRateDistribution,
)
from hotel_offer_rank.rate_freshness.service import RateFreshnessService

__all__ = [
    "FreshOfferCandidate",
    "RateFreshnessBatch",
    "RateFreshnessService",
    "RawRoomOffer",
    "StaleOfferDrop",
    "WelfordRateDistribution",
]
