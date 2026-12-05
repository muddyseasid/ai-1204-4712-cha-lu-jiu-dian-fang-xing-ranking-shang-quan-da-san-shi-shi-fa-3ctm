"""Data contracts for probability temperature scaling calibration and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass

from hotel_offer_rank.booking_scorer.contracts import ScoredHotelOffer

DEFAULT_KNOWN_ROOM_TYPES: frozenset[str] = frozenset(
    {
        "standard_queen",
        "standard_twin",
        "business_king",
        "executive_king",
        "deluxe_twin",
        "compact_single",
        "junior_suite",
    }
)


@dataclass(frozen=True)
class CalibrationConfig:
    temperature: float = 1.65
    ood_z_threshold: float = 3.5
    max_cap_multiplier: float = 2.4
    max_abs_logit: float = 9.5
    known_room_types: frozenset[str] = DEFAULT_KNOWN_ROOM_TYPES


@dataclass(frozen=True)
class CalibrationFitReport:
    temperature: float
    ece_before: float
    ece_after: float
    nll_before: float
    nll_after: float
    sample_count: int


@dataclass(frozen=True)
class CalibratedOffer:
    scored: ScoredHotelOffer
    uncalibrated_prob: float
    calibrated_prob: float
    temperature_used: float
    ood_rejected: bool
    ood_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class CalibrationBatch:
    request_id: str
    temperature_used: float
    eligible_offers: tuple[CalibratedOffer, ...]
    ood_rejected_offers: tuple[CalibratedOffer, ...]
    fit_report: CalibrationFitReport | None = None
