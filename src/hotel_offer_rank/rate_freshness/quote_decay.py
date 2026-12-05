"""Real-time quote TTL exponential decay and numerically stable Welford rate standardization."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Iterable

from hotel_offer_rank.itinerary_norm.contracts import NormalizedItinerary
from hotel_offer_rank.itinerary_norm.service import ItineraryNormService
from hotel_offer_rank.rate_freshness.contracts import (
    FreshOfferCandidate,
    RawRoomOffer,
    StaleOfferDrop,
    WelfordRateDistribution,
)

ZERO_VARIANCE_EPS = 1e-12
LN_2 = math.log(2.0)


def _parse_utc(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class WelfordRateStats:
    """Single-pass Welford online mean/variance accumulator resistant to large-offset cancellation (TRAP-32)."""

    def __init__(self) -> None:
        self._count: int = 0
        self._mean: float = 0.0
        self._m2: float = 0.0

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            return
        self._count += 1
        delta = value - self._mean
        self._mean += delta / self._count
        delta2 = value - self._mean
        self._m2 += delta * delta2

    def update_many(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(val)

    @property
    def count(self) -> int:
        return self._count

    @property
    def mean(self) -> float:
        return self._mean if self._count > 0 else 0.0

    @property
    def variance(self) -> float:
        if self._count < 2:
            return 0.0
        return max(0.0, self._m2 / self._count)

    @property
    def std(self) -> float:
        return math.sqrt(self.variance)

    def summarize(self) -> WelfordRateDistribution:
        var_val = self.variance
        std_val = math.sqrt(var_val)
        zero_guard = self._count < 2 or std_val <= ZERO_VARIANCE_EPS
        return WelfordRateDistribution(
            sample_count=self._count,
            mean_rate=self.mean,
            variance_rate=var_val,
            std_rate=0.0 if zero_guard else std_val,
            zero_variance_guarded=zero_guard,
        )

    def standardize(self, value: float) -> tuple[float, bool]:
        """Return (z_score, zero_variance_guarded) with explicit zero-variance protection."""
        if not math.isfinite(value):
            return 0.0, True
        dist = self.summarize()
        if dist.zero_variance_guarded or dist.std_rate <= ZERO_VARIANCE_EPS:
            return 0.0, True
        return (value - dist.mean_rate) / dist.std_rate, False


def compute_quote_age_seconds(request_ts: str, observed_at: str) -> float:
    req_dt = _parse_utc(request_ts)
    obs_dt = _parse_utc(observed_at)
    return (req_dt - obs_dt).total_seconds()


def evaluate_offer_freshness(
    itinerary: NormalizedItinerary,
    offers: Iterable[RawRoomOffer],
    half_life_sec: float = 360.0,
    max_future_skew_sec: float = 30.0,
) -> tuple[list[FreshOfferCandidate], list[StaleOfferDrop], WelfordRateDistribution]:
    """Filter stale, sold-out, or uncovered offers and standardize nightly rates with Welford stats."""
    req = itinerary.request
    eligible: list[tuple[RawRoomOffer, float, float, float]] = []
    dropped: list[StaleOfferDrop] = []

    safe_half_life = max(1.0, float(half_life_sec))

    for offer in offers:
        try:
            age_sec = compute_quote_age_seconds(req.request_ts, offer.observed_at)
        except ValueError:
            dropped.append(
                StaleOfferDrop(
                    offer_id=offer.offer_id,
                    hotel_id=offer.hotel_id,
                    drop_reason="invalid_observed_timestamp",
                    quote_age_sec=-1.0,
                    available_rooms=offer.available_rooms,
                )
            )
            continue

        if offer.available_rooms < req.rooms_needed:
            dropped.append(
                StaleOfferDrop(
                    offer_id=offer.offer_id,
                    hotel_id=offer.hotel_id,
                    drop_reason="insufficient_room_inventory",
                    quote_age_sec=round(age_sec, 3),
                    available_rooms=offer.available_rooms,
                )
            )
            continue

        if age_sec > float(offer.quote_ttl_sec):
            dropped.append(
                StaleOfferDrop(
                    offer_id=offer.offer_id,
                    hotel_id=offer.hotel_id,
                    drop_reason="quote_ttl_expired",
                    quote_age_sec=round(age_sec, 3),
                    available_rooms=offer.available_rooms,
                )
            )
            continue

        if age_sec < -max_future_skew_sec:
            dropped.append(
                StaleOfferDrop(
                    offer_id=offer.offer_id,
                    hotel_id=offer.hotel_id,
                    drop_reason="future_quote_timestamp_skew",
                    quote_age_sec=round(age_sec, 3),
                    available_rooms=offer.available_rooms,
                )
            )
            continue

        if not itinerary.diagnostic.valid_stay_window or not ItineraryNormService.check_quote_coverage(
            offer.valid_from,
            offer.valid_until,
            req.check_in,
            req.check_out,
        ):
            dropped.append(
                StaleOfferDrop(
                    offer_id=offer.offer_id,
                    hotel_id=offer.hotel_id,
                    drop_reason="validity_window_does_not_cover_stay",
                    quote_age_sec=round(age_sec, 3),
                    available_rooms=offer.available_rooms,
                )
            )
            continue

        if not math.isfinite(offer.nightly_rate) or offer.nightly_rate <= 0.0:
            dropped.append(
                StaleOfferDrop(
                    offer_id=offer.offer_id,
                    hotel_id=offer.hotel_id,
                    drop_reason="invalid_nightly_rate",
                    quote_age_sec=round(age_sec, 3),
                    available_rooms=offer.available_rooms,
                )
            )
            continue

        effective_age = max(0.0, age_sec)
        time_decay = math.exp(-LN_2 * effective_age / safe_half_life)
        scarcity_ratio = min(1.0, offer.available_rooms / max(1.0, float(req.rooms_needed) * 3.0))
        cushion = 0.65 + 0.35 * scarcity_ratio
        freshness_score = round(max(0.0, min(1.0, time_decay * cushion)), 6)
        eligible.append((offer, round(age_sec, 3), freshness_score, round(cushion, 6)))

    welford = WelfordRateStats()
    welford.update_many(item[0].nightly_rate for item in eligible)
    dist = welford.summarize()

    cap = max(1.0, itinerary.grade_cap_cny)
    candidates: list[FreshOfferCandidate] = []
    for offer, age_sec, freshness_score, cushion in eligible:
        z_val, z_guarded = welford.standardize(offer.nightly_rate)
        candidates.append(
            FreshOfferCandidate(
                offer=offer,
                quote_age_sec=age_sec,
                freshness_score=freshness_score,
                inventory_cushion=cushion,
                rate_z_score=round(z_val, 6),
                cap_ratio=round(offer.nightly_rate / cap, 6),
                zero_variance_guarded=z_guarded,
            )
        )

    candidates.sort(key=lambda c: c.offer.offer_id)
    dropped.sort(key=lambda d: d.offer_id)
    return candidates, dropped, dist
