"""Service entry point for M2 real-time room freshness filtering and Welford rate normalization."""

from __future__ import annotations

from typing import Iterable

from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.itinerary_norm.contracts import NormalizedItinerary
from hotel_offer_rank.rate_freshness.contracts import (
    LateRateEvent,
    PriceBackfill,
    RateFreshnessBatch,
    RawRoomOffer,
    WelfordRateDistribution,
)
from hotel_offer_rank.rate_freshness.monotonic import resolve_inline_offer_state
from hotel_offer_rank.rate_freshness.quote_decay import (
    WelfordRateStats,
    evaluate_offer_freshness,
)


class RateFreshnessService:
    """Evaluates room availability, TTL decay, half-open date coverage, and Welford rate z-scores."""

    def __init__(self, ledger: StayLedger | None = None, half_life_sec: float = 360.0) -> None:
        self._ledger = ledger
        self._half_life_sec = half_life_sec

    def filter_and_standardize(
        self,
        itinerary: NormalizedItinerary,
        offers: Iterable[RawRoomOffer] | None = None,
        half_life_sec: float | None = None,
    ) -> RateFreshnessBatch:
        revision = 0
        monotonic_events: tuple[LateRateEvent, ...] = ()
        price_backfills: tuple[PriceBackfill, ...] = ()

        if offers is None and self._ledger is not None:
            revision, rows, ledger_events, ledger_backfills = (
                self._ledger.resolve_monotonic_rate_state()
            )
            resolved_offers = [
                RawRoomOffer(
                    offer_id=r.offer_id,
                    hotel_id=r.hotel_id,
                    hotel_name=r.hotel_name,
                    chain_group=r.chain_group,
                    district=r.district,
                    room_type=r.room_type,
                    tier=r.tier,
                    nightly_rate=r.nightly_rate,
                    available_rooms=r.available_rooms,
                    valid_from=r.valid_from,
                    valid_until=r.valid_until,
                    observed_at=r.observed_at,
                    quote_ttl_sec=r.quote_ttl_sec,
                    distance_km=r.distance_km,
                    commission_rate=r.commission_rate,
                    base_relevance=r.base_relevance,
                    revision=r.revision,
                    price_backfill=bool(r.backfill_flag or r.backfill_price is not None),
                    backfill_price=r.backfill_price,
                    new_agreement=bool(r.agreement_status and r.agreement_status.lower() in {
                        "new", "newly_signed", "newly_signed_agreement", "new_contract",
                        "newly_contracted", "onboarding", "cold_start", "signed_new",
                    }),
                    agreement_status=r.agreement_status,
                    agreement_signed_at=r.agreement_signed_at,
                )
                for r in rows
            ]
            monotonic_events = tuple(
                LateRateEvent(
                    offer_id=e.offer_id,
                    hotel_id=e.hotel_id,
                    late_observed_at=e.late_observed_at,
                    effective_observed_at=e.effective_observed_at,
                    action=e.action,
                    price_backfill_rate=e.backfill_rate,
                    marker=e.marker,
                )
                for e in ledger_events
            )
            price_backfills = tuple(
                PriceBackfill(
                    offer_id=b.offer_id,
                    source_observed_at=b.source_observed_at,
                    backfilled_rate=b.backfilled_rate,
                    marker=b.marker,
                )
                for b in ledger_backfills
            )
        else:
            raw_offers = list(offers or ())
            resolved_offers, monotonic_events, price_backfills = resolve_inline_offer_state(raw_offers)
            if resolved_offers:
                revision = max(o.revision for o in resolved_offers)

        candidates, dropped, distribution = evaluate_offer_freshness(
            itinerary=itinerary,
            offers=resolved_offers,
            half_life_sec=self._half_life_sec if half_life_sec is None else half_life_sec,
        )
        return RateFreshnessBatch(
            rate_revision=revision,
            fresh_candidates=tuple(candidates),
            dropped_offers=tuple(dropped),
            rate_distribution=distribution,
            monotonic_events=monotonic_events,
            price_backfills=price_backfills,
        )

    @staticmethod
    def compute_welford_stats(rates: Iterable[float]) -> tuple[WelfordRateDistribution, list[float]]:
        stats = WelfordRateStats()
        rate_list = list(rates)
        stats.update_many(rate_list)
        dist = stats.summarize()
        z_scores = [round(stats.standardize(val)[0], 6) for val in rate_list]
        return dist, z_scores
