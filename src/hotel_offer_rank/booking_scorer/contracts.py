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
    # 冷启探索通道权重：默认 0 保持既有四路融合不变；仅在存在新签零单
    # 协议酒店时由评分器派生为非零并对其余四路权重做等比归一。
    cold_start_exploration: float = 0.0

    def as_dict(self) -> dict[str, float]:
        return {
            "ips_conversion": max(0.0, float(self.ips_conversion)),
            "freshness": max(0.0, float(self.freshness)),
            "rate_value": max(0.0, float(self.rate_value)),
            "relevance": max(0.0, float(self.relevance)),
            "cold_start_exploration": max(0.0, float(self.cold_start_exploration)),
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
    # 细化至酒店+房型的 SNIPS 去偏转化率（ips_debiased_conv 即取该值）
    room_type_ips_conv: float = 0.0
    # 房型单元格样本不足时回退到的酒店级去偏率（诊断/审计用）
    hotel_ips_conv: float | None = None
    conversion_granularity: str = "room_type"
    # 新签零单协议酒店冷启探索
    cold_start_exploration: bool = False
    exploration_bonus: float = 0.0
    exploration_signal: float = 0.0


@dataclass(frozen=True)
class BookingScoreBatch:
    request_id: str
    rate_revision: int
    rrf_k: int
    scored_offers: tuple[ScoredHotelOffer, ...]
    ips_hotel_rates: dict[str, float] = field(default_factory=dict)
    ips_room_type_rates: dict[str, float] = field(default_factory=dict)
    cold_start_offer_ids: tuple[str, ...] = ()
    cold_start_hotel_ids: tuple[str, ...] = ()
