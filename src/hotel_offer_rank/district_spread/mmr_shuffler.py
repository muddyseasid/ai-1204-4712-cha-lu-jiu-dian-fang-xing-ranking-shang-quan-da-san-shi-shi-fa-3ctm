"""Sliding-window Maximal Marginal Relevance (MMR) shuffler for hotel chain and district diversity."""

from __future__ import annotations

import math
from collections import Counter
from typing import Sequence

from hotel_offer_rank.calibration_head.contracts import CalibratedOffer
from hotel_offer_rank.district_spread.contracts import (
    DiversifiedOffer,
    DiversityMetrics,
    SpreadConfig,
)


def compute_offer_similarity(
    left: CalibratedOffer,
    right: CalibratedOffer,
    config: SpreadConfig,
) -> float:
    """Measure redundancy between two hotel offers across hotel, chain group, district, and tier."""
    lo = left.scored.candidate.offer
    ro = right.scored.candidate.offer

    if lo.hotel_id == ro.hotel_id:
        return 1.0

    sim = 0.0
    if lo.chain_group == ro.chain_group:
        sim += 0.58
        if lo.commission_rate >= config.commission_flood_threshold:
            sim += config.commission_repeat_penalty
    if lo.district == ro.district:
        sim += 0.34
    if lo.tier == ro.tier:
        sim += 0.08
    return min(1.0, sim)


def _window_violates_caps(
    candidate: CalibratedOffer,
    recent_window: Sequence[CalibratedOffer],
    config: SpreadConfig,
) -> bool:
    if not recent_window:
        return False
    offer = candidate.scored.candidate.offer
    chain_hits = sum(
        1 for item in recent_window if item.scored.candidate.offer.chain_group == offer.chain_group
    )
    district_hits = sum(
        1 for item in recent_window if item.scored.candidate.offer.district == offer.district
    )
    if chain_hits >= max(1, config.max_chain_in_window):
        return True
    if district_hits >= max(1, config.max_district_in_window):
        return True
    return False


def _relevance_utility(item: CalibratedOffer) -> float:
    return 0.72 * item.calibrated_prob + 0.28 * min(1.0, item.scored.rrf_score * 45.0)


def compute_diversity_metrics(ranked: Sequence[DiversifiedOffer]) -> DiversityMetrics:
    total = len(ranked)
    if total == 0:
        return DiversityMetrics(
            total_ranked=0,
            distinct_chains=0,
            distinct_districts=0,
            chain_coverage_ratio=0.0,
            district_entropy=0.0,
            max_consecutive_chain=0,
            relaxed_slots=0,
        )

    chains = [item.calibrated.scored.candidate.offer.chain_group for item in ranked]
    districts = [item.calibrated.scored.candidate.offer.district for item in ranked]

    district_counts = Counter(districts)
    entropy = 0.0
    for count in district_counts.values():
        p = count / total
        if p > 0.0:
            entropy -= p * math.log2(p)

    max_streak = 1
    current_streak = 1
    for idx in range(1, total):
        if chains[idx] == chains[idx - 1]:
            current_streak += 1
            if current_streak > max_streak:
                max_streak = current_streak
        else:
            current_streak = 1

    relaxed = sum(1 for item in ranked if item.diversity_relaxed)
    return DiversityMetrics(
        total_ranked=total,
        distinct_chains=len(set(chains)),
        distinct_districts=len(set(districts)),
        chain_coverage_ratio=round(len(set(chains)) / total, 6),
        district_entropy=round(entropy, 6),
        max_consecutive_chain=max_streak,
        relaxed_slots=relaxed,
    )


def apply_sliding_window_mmr(
    eligible_offers: Sequence[CalibratedOffer],
    config: SpreadConfig,
    max_items: int | None = None,
) -> tuple[list[DiversifiedOffer], DiversityMetrics]:
    """Re-rank calibrated offers using sliding-window MMR to prevent chain/district flooding."""
    pool = sorted(
        (item for item in eligible_offers if not item.ood_rejected),
        key=lambda c: (-_relevance_utility(c), c.scored.candidate.offer.offer_id),
    )
    if not pool:
        return [], compute_diversity_metrics([])

    target_count = len(pool) if max_items is None else min(len(pool), max(0, int(max_items)))
    lam = max(0.0, min(1.0, float(config.lambda_rel)))
    win_size = max(1, int(config.window_size))

    selected: list[DiversifiedOffer] = []
    remaining = list(pool)

    while remaining and len(selected) < target_count:
        window_slice = [item.calibrated for item in selected[-win_size:]]
        strict_candidates = [
            cand for cand in remaining if not _window_violates_caps(cand, window_slice, config)
        ]
        relaxed = False
        active_pool = strict_candidates
        if not active_pool:
            active_pool = remaining
            relaxed = True

        best_cand: CalibratedOffer | None = None
        best_mmr = -1e9
        best_sim = 0.0

        for cand in active_pool:
            rel = _relevance_utility(cand)
            if window_slice:
                max_sim = max(compute_offer_similarity(cand, prev, config) for prev in window_slice)
            else:
                max_sim = 0.0
            mmr_val = lam * rel - (1.0 - lam) * max_sim
            if best_cand is None or (mmr_val > best_mmr + 1e-12) or (
                abs(mmr_val - best_mmr) <= 1e-12
                and cand.scored.candidate.offer.offer_id < best_cand.scored.candidate.offer.offer_id
            ):
                best_cand = cand
                best_mmr = mmr_val
                best_sim = max_sim

        assert best_cand is not None
        selected.append(
            DiversifiedOffer(
                calibrated=best_cand,
                rank_position=len(selected) + 1,
                mmr_score=round(best_mmr, 6),
                window_max_similarity=round(best_sim, 6),
                diversity_relaxed=relaxed,
            )
        )
        remaining.remove(best_cand)

    metrics = compute_diversity_metrics(selected)
    return selected, metrics
