"""Temperature scaling calibration (ECE reduction) and explicit OOD hotel offer rejection."""

from __future__ import annotations

import math
from typing import Sequence

from hotel_offer_rank.booking_scorer.contracts import ScoredHotelOffer
from hotel_offer_rank.calibration_head.contracts import (
    CalibratedOffer,
    CalibrationConfig,
    CalibrationFitReport,
)

GOLDEN_RATIO_CONJ = (math.sqrt(5.0) - 1.0) / 2.0


def stable_sigmoid(logit: float) -> float:
    if not math.isfinite(logit):
        return 0.5
    if logit >= 0.0:
        z = math.exp(-min(logit, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(logit, -60.0))
    return z / (1.0 + z)


def compute_ece(
    probabilities: Sequence[float],
    labels: Sequence[int],
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error across equal-width confidence bins."""
    n = min(len(probabilities), len(labels))
    if n == 0:
        return 0.0
    bins = max(2, int(num_bins))
    bucket_probs: list[list[float]] = [[] for _ in range(bins)]
    bucket_labels: list[list[int]] = [[] for _ in range(bins)]

    for prob, label in zip(probabilities[:n], labels[:n]):
        clipped = max(0.0, min(1.0, float(prob)))
        idx = min(bins - 1, int(clipped * bins))
        bucket_probs[idx].append(clipped)
        bucket_labels[idx].append(1 if int(label) > 0 else 0)

    ece = 0.0
    for probs_in_bin, labels_in_bin in zip(bucket_probs, bucket_labels):
        count = len(probs_in_bin)
        if count == 0:
            continue
        avg_conf = sum(probs_in_bin) / count
        avg_acc = sum(labels_in_bin) / count
        ece += (count / n) * abs(avg_acc - avg_conf)
    return round(ece, 6)


def compute_nll(
    logits: Sequence[float],
    labels: Sequence[int],
    temperature: float,
) -> float:
    n = min(len(logits), len(labels))
    if n == 0:
        return 0.0
    temp = max(1e-4, float(temperature))
    total = 0.0
    for raw_logit, label in zip(logits[:n], labels[:n]):
        scaled = float(raw_logit) / temp
        y = 1.0 if int(label) > 0 else 0.0
        # Numerically stable binary cross-entropy: log(1 + exp(s)) - y * s
        if scaled >= 0.0:
            loss = scaled + math.log1p(math.exp(-min(scaled, 60.0))) - y * scaled
        else:
            loss = math.log1p(math.exp(max(scaled, -60.0))) - y * scaled
        total += loss
    return total / n


def fit_temperature_scaling(
    logits: Sequence[float],
    labels: Sequence[int],
    t_min: float = 0.25,
    t_max: float = 8.0,
    num_bins: int = 8,
) -> CalibrationFitReport:
    """Optimize positive scalar temperature T minimizing NLL to reduce calibration error (TRAP-44)."""
    n = min(len(logits), len(labels))
    if n == 0:
        return CalibrationFitReport(
            temperature=1.0,
            ece_before=0.0,
            ece_after=0.0,
            nll_before=0.0,
            nll_after=0.0,
            sample_count=0,
        )

    uncal_probs = [stable_sigmoid(x) for x in logits[:n]]
    ece_before = compute_ece(uncal_probs, labels[:n], num_bins=num_bins)
    nll_before = compute_nll(logits[:n], labels[:n], temperature=1.0)

    # Coarse log-spaced grid scan followed by golden-section refinement
    grid_points = 40
    log_lo = math.log(max(0.05, t_min))
    log_hi = math.log(max(t_min + 0.1, t_max))
    best_t = 1.0
    best_loss = compute_nll(logits[:n], labels[:n], 1.0)
    best_idx = 0
    grid_ts: list[float] = []
    for idx in range(grid_points + 1):
        t_val = math.exp(log_lo + (log_hi - log_lo) * (idx / grid_points))
        grid_ts.append(t_val)
        loss = compute_nll(logits[:n], labels[:n], t_val)
        if loss < best_loss:
            best_loss = loss
            best_t = t_val
            best_idx = idx

    left = grid_ts[max(0, best_idx - 1)]
    right = grid_ts[min(grid_points, best_idx + 1)]
    c = right - GOLDEN_RATIO_CONJ * (right - left)
    d = left + GOLDEN_RATIO_CONJ * (right - left)
    fc = compute_nll(logits[:n], labels[:n], c)
    fd = compute_nll(logits[:n], labels[:n], d)

    for _ in range(32):
        if fc < fd:
            right = d
            d = c
            fd = fc
            c = right - GOLDEN_RATIO_CONJ * (right - left)
            fc = compute_nll(logits[:n], labels[:n], c)
        else:
            left = c
            c = d
            fc = fd
            d = left + GOLDEN_RATIO_CONJ * (right - left)
            fd = compute_nll(logits[:n], labels[:n], d)

    refined_t = 0.5 * (left + right)
    refined_loss = compute_nll(logits[:n], labels[:n], refined_t)
    final_t = refined_t if refined_loss <= best_loss else best_t
    final_loss = min(refined_loss, best_loss)

    cal_probs = [stable_sigmoid(x / final_t) for x in logits[:n]]
    ece_after = compute_ece(cal_probs, labels[:n], num_bins=num_bins)

    return CalibrationFitReport(
        temperature=round(final_t, 6),
        ece_before=ece_before,
        ece_after=ece_after,
        nll_before=round(nll_before, 6),
        nll_after=round(final_loss, 6),
        sample_count=n,
    )


def detect_ood_reasons(
    scored: ScoredHotelOffer,
    config: CalibrationConfig,
) -> tuple[str, ...]:
    """Identify OOD hotel offers (unknown room taxonomy, extreme rate anomaly, or invalid logit)."""
    reasons: list[str] = []
    cand = scored.candidate
    offer = cand.offer

    if offer.room_type not in config.known_room_types:
        reasons.append(f"unknown_room_type:{offer.room_type}")

    if abs(cand.rate_z_score) > config.ood_z_threshold:
        reasons.append(f"extreme_rate_zscore:{cand.rate_z_score:.3f}")

    if cand.cap_ratio > config.max_cap_multiplier:
        reasons.append(f"extreme_cap_multiplier:{cand.cap_ratio:.2f}x")

    if not math.isfinite(scored.raw_booking_logit) or abs(scored.raw_booking_logit) > config.max_abs_logit:
        reasons.append("logit_out_of_bounds")

    return tuple(reasons)


def calibrate_scored_offer(
    scored: ScoredHotelOffer,
    config: CalibrationConfig,
) -> CalibratedOffer:
    temp = max(1e-4, float(config.temperature))
    uncal = round(stable_sigmoid(scored.raw_booking_logit), 6)
    ood_reasons = detect_ood_reasons(scored, config)
    if ood_reasons:
        return CalibratedOffer(
            scored=scored,
            uncalibrated_prob=uncal,
            calibrated_prob=0.0,
            temperature_used=round(temp, 6),
            ood_rejected=True,
            ood_reasons=ood_reasons,
        )
    cal = round(stable_sigmoid(scored.raw_booking_logit / temp), 6)
    return CalibratedOffer(
        scored=scored,
        uncalibrated_prob=uncal,
        calibrated_prob=cal,
        temperature_used=round(temp, 6),
        ood_rejected=False,
        ood_reasons=(),
    )
