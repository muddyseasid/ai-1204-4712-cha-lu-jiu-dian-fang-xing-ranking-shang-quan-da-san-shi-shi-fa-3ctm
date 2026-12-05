"""Data contracts for IPS-debiased hotel booking scoring and RRF multi-channel fusion."""

from __future__ import annotations

from dataclasses import dataclass, field

from hotel_offer_rank.rate_freshness.contracts import FreshOfferCandidate


@dataclass(frozen=True)
class ChannelWeights:
    ips_conversion: float = 0.34
    freshness: float = 0.22
    rate_value: float = 0.24
    relevance: float = 0.20

    def as_dict(self) -> dict[str, float]:
        return {
            "ips_conversion": max(0.0, float(self.ips_conversion)),
            "freshness": max(0.0, float(self.freshness)),
            "rate_value": max(0.0, float(self.rate_value)),
            "relevance": max(0.0, float(self.relevance)),
        }


@dataclass(frozen=True)
class ScoredHotelOffer:
    candidate: FreshOfferCandidate
    ips_debiased_conv: float
    rate_value_score: float
    relevance_score: float
    channel_ranks: dict[str, int] = field(default_factory=dict)
    rrf_score: float = 0.0
    raw_booking_logit: float = 0.0


@dataclass(frozen=True)
class BookingScoreBatch:
    request_id: str
    rate_revision: int
    rrf_k: int
    scored_offers: tuple[ScoredHotelOffer, ...]
    ips_hotel_rates: dict[str, float] = field(default_factory=dict)
