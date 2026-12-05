"""Data contracts for room-rate freshness filtering and Welford rate standardization."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RawRoomOffer:
    offer_id: str
    hotel_id: str
    hotel_name: str
    chain_group: str
    district: str
    room_type: str
    tier: str
    nightly_rate: float
    available_rooms: int
    valid_from: str
    valid_until: str
    observed_at: str
    quote_ttl_sec: int = 900
    distance_km: float = 1.5
    commission_rate: float = 0.12
    base_relevance: float = 0.75
    revision: int = 0

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "RawRoomOffer":
        return cls(
            offer_id=str(raw["offer_id"]),
            hotel_id=str(raw["hotel_id"]),
            hotel_name=str(raw["hotel_name"]),
            chain_group=str(raw["chain_group"]),
            district=str(raw["district"]),
            room_type=str(raw["room_type"]),
            tier=str(raw["tier"]),
            nightly_rate=float(raw["nightly_rate"]),
            available_rooms=int(raw["available_rooms"]),
            valid_from=str(raw["valid_from"]),
            valid_until=str(raw["valid_until"]),
            observed_at=str(raw["observed_at"]),
            quote_ttl_sec=max(1, int(raw.get("quote_ttl_sec", 900))),
            distance_km=float(raw.get("distance_km", 1.5)),
            commission_rate=float(raw.get("commission_rate", 0.12)),
            base_relevance=float(raw.get("base_relevance", 0.75)),
            revision=int(raw.get("revision", 0)),
        )


@dataclass(frozen=True)
class WelfordRateDistribution:
    sample_count: int
    mean_rate: float
    variance_rate: float
    std_rate: float
    zero_variance_guarded: bool


@dataclass(frozen=True)
class FreshOfferCandidate:
    offer: RawRoomOffer
    quote_age_sec: float
    freshness_score: float
    inventory_cushion: float
    rate_z_score: float
    cap_ratio: float
    zero_variance_guarded: bool


@dataclass(frozen=True)
class StaleOfferDrop:
    offer_id: str
    hotel_id: str
    drop_reason: str
    quote_age_sec: float
    available_rooms: int


@dataclass(frozen=True)
class RateFreshnessBatch:
    rate_revision: int
    fresh_candidates: tuple[FreshOfferCandidate, ...]
    dropped_offers: tuple[StaleOfferDrop, ...]
    rate_distribution: WelfordRateDistribution
