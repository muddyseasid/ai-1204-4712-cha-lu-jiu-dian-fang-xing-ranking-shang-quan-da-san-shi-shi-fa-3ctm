"""Data contracts for room-rate freshness filtering and Welford rate standardization."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hotel_offer_rank.core.rate_monotonic import extract_new_agreement_marker, extract_price_backfill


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
    # 乱序晚到报价的补录价格标记（价格补充与房态单调性解耦）
    price_backfill: bool = False
    backfill_price: float | None = None
    # 新签协议酒店冷启信号
    new_agreement: bool = False
    agreement_status: str = ""
    agreement_signed_at: str | None = None

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "RawRoomOffer":
        backfill_rate, _backfill_marker = extract_price_backfill(raw)
        is_new_agreement, signed_at, agreement_marker = extract_new_agreement_marker(raw)
        explicit_new_flag = bool(
            raw.get("new_agreement")
            or raw.get("newly_signed")
            or raw.get("is_new_agreement")
            or raw.get("new_contract")
            or raw.get("cold_start")
        )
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
            price_backfill=bool(backfill_rate is not None and _backfill_marker)
            or bool(raw.get("price_backfill") or raw.get("is_backfill") or raw.get("backfill")),
            backfill_price=(
                float(raw["backfill_price"])
                if raw.get("backfill_price") is not None
                else (float(raw["backfilled_rate"]) if raw.get("backfilled_rate") is not None else backfill_rate)
            ),
            new_agreement=bool(explicit_new_flag or is_new_agreement),
            agreement_status=str(
                raw.get("agreement_status")
                or raw.get("contract_status")
                or raw.get("partner_status")
                or (agreement_marker if agreement_marker and "status" in agreement_marker else "")
            ),
            agreement_signed_at=(
                str(raw["agreement_signed_at"])
                if raw.get("agreement_signed_at") is not None
                else (str(raw["signed_at"]) if raw.get("signed_at") is not None else signed_at)
            ),
        )


@dataclass(frozen=True)
class LateRateEvent:
    """Monotonic arbitration note for a late/out-of-order room-state packet."""

    offer_id: str
    hotel_id: str
    late_observed_at: str
    effective_observed_at: str
    action: str
    price_backfill_rate: float | None = None
    marker: str = ""


@dataclass(frozen=True)
class PriceBackfill:
    """A backfilled supplementary price captured from a late quote."""

    offer_id: str
    source_observed_at: str
    backfilled_rate: float
    marker: str = ""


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
    monotonic_events: tuple[LateRateEvent, ...] = field(default_factory=tuple)
    price_backfills: tuple[PriceBackfill, ...] = field(default_factory=tuple)
