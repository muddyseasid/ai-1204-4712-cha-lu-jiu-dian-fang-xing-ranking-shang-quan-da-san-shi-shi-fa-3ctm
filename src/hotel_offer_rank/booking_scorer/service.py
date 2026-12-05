"""Service entry point for M3 IPS-debiased booking conversion scoring and batch invariant RRF fusion."""

from __future__ import annotations

from typing import Iterable, Sequence

from hotel_offer_rank.booking_scorer.contracts import (
    BookingScoreBatch,
    ChannelWeights,
)
from hotel_offer_rank.booking_scorer.rank_fusion import (
    DEFAULT_RRF_K,
    estimate_ips_debiased_hotel_rates,
    estimate_ips_debiased_room_type_rates,
    fuse_channels_rrf,
    position_propensity,
    score_single_itinerary,
)
from hotel_offer_rank.itinerary_norm.contracts import BookingRecord, NormalizedItinerary
from hotel_offer_rank.rate_freshness.contracts import RateFreshnessBatch


class BookingScorerService:
    """Produces batch invariant IPS-debiased and RRF-fused booking scores for fresh hotel offers."""

    def __init__(
        self,
        weights: ChannelWeights | None = None,
        rrf_k: int = DEFAULT_RRF_K,
    ) -> None:
        self._weights = weights or ChannelWeights()
        self._rrf_k = max(1, int(rrf_k))

    def score_single(
        self,
        itinerary: NormalizedItinerary,
        freshness_batch: RateFreshnessBatch,
        channel_scales: dict[str, float] | None = None,
        cold_start_hotel_ids: Iterable[str] | None = None,
    ) -> BookingScoreBatch:
        return score_single_itinerary(
            itinerary=itinerary,
            freshness_batch=freshness_batch,
            weights=self._weights,
            rrf_k=self._rrf_k,
            channel_scales=channel_scales,
            cold_start_hotel_ids=cold_start_hotel_ids,
        )

    def score_batch(
        self,
        items: Sequence[tuple[NormalizedItinerary, RateFreshnessBatch]],
        channel_scales: dict[str, float] | None = None,
        cold_start_hotel_ids: Iterable[str] | None = None,
    ) -> list[BookingScoreBatch]:
        """Score a batch of search queries with strict per-query isolation (TRAP-53)."""
        return [
            self.score_single(
                itinerary=itinerary,
                freshness_batch=fresh_batch,
                channel_scales=channel_scales,
                cold_start_hotel_ids=cold_start_hotel_ids,
            )
            for itinerary, fresh_batch in items
        ]

    @staticmethod
    def estimate_ips_rates(
        pit_bookings: Iterable[BookingRecord],
        prior_rate: float = 0.30,
    ) -> dict[str, float]:
        return estimate_ips_debiased_hotel_rates(pit_bookings, prior_rate=prior_rate)

    @staticmethod
    def estimate_ips_room_type_rates(
        pit_bookings: Iterable[BookingRecord],
        prior_rate: float = 0.30,
    ) -> dict[str, float]:
        """Room-type-granular SNIPS rates with hierarchical shrinkage to hotel level."""
        return estimate_ips_debiased_room_type_rates(pit_bookings, prior_rate=prior_rate)

    @staticmethod
    def propensity_at_rank(rank: int) -> float:
        return position_propensity(rank)

    def fuse_raw_channels(
        self,
        channel_scores: dict[str, dict[str, float]],
    ) -> tuple[dict[str, float], dict[str, dict[str, int]]]:
        return fuse_channels_rrf(channel_scores, weights=self._weights, rrf_k=self._rrf_k)
