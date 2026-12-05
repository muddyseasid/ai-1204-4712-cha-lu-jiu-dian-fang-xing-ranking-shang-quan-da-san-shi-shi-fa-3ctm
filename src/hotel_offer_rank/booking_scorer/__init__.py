"""Public facade for M3 IPS-debiased booking propensity scoring and RRF fusion."""

from hotel_offer_rank.booking_scorer.contracts import (
    BookingScoreBatch,
    ChannelWeights,
    ScoredHotelOffer,
)
from hotel_offer_rank.booking_scorer.service import BookingScorerService

__all__ = [
    "BookingScoreBatch",
    "BookingScorerService",
    "ChannelWeights",
    "ScoredHotelOffer",
]
