"""Data contracts for sliding-window MMR district and chain-group diversity re-ranking."""

from __future__ import annotations

from dataclasses import dataclass

from hotel_offer_rank.calibration_head.contracts import CalibratedOffer


@dataclass(frozen=True)
class SpreadConfig:
    lambda_rel: float = 0.68
    window_size: int = 4
    max_chain_in_window: int = 2
    max_district_in_window: int = 2
    commission_flood_threshold: float = 0.17
    commission_repeat_penalty: float = 0.08


@dataclass(frozen=True)
class DiversifiedOffer:
    calibrated: CalibratedOffer
    rank_position: int
    mmr_score: float
    window_max_similarity: float
    diversity_relaxed: bool


@dataclass(frozen=True)
class DiversityMetrics:
    total_ranked: int
    distinct_chains: int
    distinct_districts: int
    chain_coverage_ratio: float
    district_entropy: float
    max_consecutive_chain: int
    relaxed_slots: int


@dataclass(frozen=True)
class DistrictSpreadResult:
    request_id: str
    ranked_offers: tuple[DiversifiedOffer, ...]
    metrics: DiversityMetrics
