"""Public facade for M3 IPS-debiased booking propensity scoring and RRF fusion."""

from hotel_offer_rank.booking_scorer.contracts import (
    BookingScoreBatch,
    ChannelWeights,
    ScoredHotelOffer,
)
from hotel_offer_rank.booking_scorer.rank_fusion import (
    detect_cold_start_offers,
    estimate_ips_debiased_hotel_rates,
    estimate_ips_debiased_room_type_rates,
    room_type_rate_key,
)
from hotel_offer_rank.booking_scorer.service import BookingScorerService

__all__ = [
    "BookingScoreBatch",
    "BookingScorerService",
    "ChannelWeights",
    "ScoredHotelOffer",
    "detect_cold_start_offers",
    "estimate_ips_debiased_hotel_rates",
    "estimate_ips_debiased_room_type_rates",
    "room_type_rate_key",
]
