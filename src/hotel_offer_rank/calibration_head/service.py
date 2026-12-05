"""Service entry point for M4 probability temperature calibration and OOD offer rejection."""

from __future__ import annotations

from typing import Sequence

from hotel_offer_rank.booking_scorer.contracts import BookingScoreBatch
from hotel_offer_rank.calibration_head.contracts import (
    CalibratedOffer,
    CalibrationBatch,
    CalibrationConfig,
    CalibrationFitReport,
)
from hotel_offer_rank.calibration_head.temp_calibrator import (
    calibrate_scored_offer,
    compute_ece,
    fit_temperature_scaling,
    stable_sigmoid,
)


class CalibrationHeadService:
    """Calibrates raw booking logits via temperature scaling and flags OOD offers explicitly."""

    def __init__(self, config: CalibrationConfig | None = None) -> None:
        self._config = config or CalibrationConfig()

    def fit_temperature(
        self,
        validation_pairs: Sequence[tuple[float, int]],
        num_bins: int = 8,
    ) -> CalibrationFitReport:
        logits = [float(p[0]) for p in validation_pairs]
        labels = [int(p[1]) for p in validation_pairs]
        return fit_temperature_scaling(logits, labels, num_bins=num_bins)

    def calibrate_batch(
        self,
        score_batch: BookingScoreBatch,
        validation_pairs: Sequence[tuple[float, int]] | None = None,
        config_override: CalibrationConfig | None = None,
    ) -> CalibrationBatch:
        base_cfg = config_override or self._config
        fit_report: CalibrationFitReport | None = None
        active_cfg = base_cfg

        if validation_pairs:
            fit_report = self.fit_temperature(validation_pairs)
            active_cfg = CalibrationConfig(
                temperature=fit_report.temperature,
                ood_z_threshold=base_cfg.ood_z_threshold,
                max_cap_multiplier=base_cfg.max_cap_multiplier,
                max_abs_logit=base_cfg.max_abs_logit,
                known_room_types=base_cfg.known_room_types,
            )

        eligible: list[CalibratedOffer] = []
        rejected: list[CalibratedOffer] = []
        for item in score_batch.scored_offers:
            cal_offer = calibrate_scored_offer(item, active_cfg)
            if cal_offer.ood_rejected:
                rejected.append(cal_offer)
            else:
                eligible.append(cal_offer)

        eligible.sort(
            key=lambda c: (-c.calibrated_prob, -c.scored.rrf_score, c.scored.candidate.offer.offer_id)
        )
        rejected.sort(key=lambda c: c.scored.candidate.offer.offer_id)

        return CalibrationBatch(
            request_id=score_batch.request_id,
            temperature_used=active_cfg.temperature,
            eligible_offers=tuple(eligible),
            ood_rejected_offers=tuple(rejected),
            fit_report=fit_report,
        )

    @staticmethod
    def evaluate_ece(
        logits: Sequence[float],
        labels: Sequence[int],
        temperature: float = 1.0,
        num_bins: int = 8,
    ) -> float:
        temp = max(1e-4, float(temperature))
        probs = [stable_sigmoid(float(val) / temp) for val in logits]
        return compute_ece(probs, labels, num_bins=num_bins)
