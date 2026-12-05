"""IPS exposure position debiasing, scale-invariant RRF fusion, and batch invariant scoring."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable

from hotel_offer_rank.booking_scorer.contracts import (
    BookingScoreBatch,
    ChannelWeights,
    ScoredHotelOffer,
)
from hotel_offer_rank.itinerary_norm.contracts import BookingRecord, NormalizedItinerary
from hotel_offer_rank.rate_freshness.contracts import FreshOfferCandidate, RateFreshnessBatch

DEFAULT_RRF_K = 60
DEFAULT_IPS_GAMMA = 0.85
MIN_PROPENSITY_FLOOR = 0.12


def position_propensity(
    impression_rank: int,
    gamma: float = DEFAULT_IPS_GAMMA,
    floor: float = MIN_PROPENSITY_FLOOR,
) -> float:
    """Compute examination propensity p(pos) = max(floor, pos^(-gamma)) for IPS debiasing."""
    pos = max(1, int(impression_rank))
    raw = 1.0 / (float(pos) ** gamma)
    return max(floor, min(1.0, raw))


def estimate_ips_debiased_hotel_rates(
    pit_bookings: Iterable[BookingRecord],
    prior_rate: float = 0.30,
    prior_strength: float = 2.5,
    gamma: float = DEFAULT_IPS_GAMMA,
    propensity_floor: float = MIN_PROPENSITY_FLOOR,
) -> dict[str, float]:
    """Self-normalized IPS (SNIPS) booking conversion estimator removing top-slot exposure bias (TRAP-50)."""
    weighted_conv: dict[str, float] = defaultdict(float)
    weighted_impr: dict[str, float] = defaultdict(float)

    for rec in pit_bookings:
        prop = position_propensity(rec.impression_rank, gamma=gamma, floor=propensity_floor)
        inv_prop = 1.0 / prop
        weighted_impr[rec.hotel_id] += inv_prop
        if rec.converted > 0:
            weighted_conv[rec.hotel_id] += inv_prop

    hotel_rates: dict[str, float] = {}
    for hotel_id in sorted(weighted_impr):
        numerator = weighted_conv[hotel_id] + prior_strength * prior_rate
        denominator = weighted_impr[hotel_id] + prior_strength
        hotel_rates[hotel_id] = round(max(0.0, min(1.0, numerator / denominator)), 6)
    return hotel_rates


def _compute_rate_value_score(candidate: FreshOfferCandidate, grade_cap: float) -> float:
    """Higher score for rates comfortably under corporate travel cap with smooth tail penalty."""
    safe_cap = max(1.0, grade_cap)
    ratio = candidate.offer.nightly_rate / safe_cap
    if ratio <= 1.0:
        return round(1.0 - 0.35 * ratio, 6)
    excess = ratio - 1.0
    return round(max(0.01, 0.65 * math.exp(-2.2 * excess)), 6)


def _compute_relevance_score(
    candidate: FreshOfferCandidate,
    itinerary: NormalizedItinerary,
) -> float:
    offer = candidate.offer
    profile = itinerary.traveler_profile
    district_match = 1.0 if offer.district == itinerary.request.target_district else 0.45
    distance_factor = math.exp(-0.18 * max(0.0, offer.distance_km))
    repeat_bonus = min(0.18, 0.09 * profile.hotel_repeat_counts.get(offer.hotel_id, 0))
    room_pref_bonus = 0.06 if offer.room_type in profile.preferred_room_types else 0.0
    combined = (
        0.48 * offer.base_relevance
        + 0.24 * district_match
        + 0.16 * distance_factor
        + repeat_bonus
        + room_pref_bonus
    )
    return round(max(0.0, min(1.25, combined)), 6)


def _rank_channel_descending(items: list[tuple[str, float]]) -> dict[str, int]:
    """Assign 1-based ordinal ranks descending by score with deterministic offer_id tie-break."""
    ordered = sorted(items, key=lambda pair: (-pair[1], pair[0]))
    return {offer_id: idx for idx, (offer_id, _) in enumerate(ordered, start=1)}


def fuse_channels_rrf(
    channel_scores: dict[str, dict[str, float]],
    weights: ChannelWeights,
    rrf_k: int = DEFAULT_RRF_K,
) -> tuple[dict[str, float], dict[str, dict[str, int]]]:
    """Scale-invariant Reciprocal Rank Fusion over heterogeneous scoring channels (TRAP-50).

    Rescaling any channel's raw score by an arbitrary positive constant preserves channel
    ordinal ranks and therefore leaves fused RRF scores and ordering completely unchanged.
    """
    weight_map = weights.as_dict()
    safe_k = max(1, int(rrf_k))
    offer_ids = sorted({oid for ch_map in channel_scores.values() for oid in ch_map})

    ranks_by_channel: dict[str, dict[str, int]] = {}
    for ch_name, score_map in channel_scores.items():
        pairs = [(oid, float(score_map.get(oid, 0.0))) for oid in offer_ids]
        ranks_by_channel[ch_name] = _rank_channel_descending(pairs)

    fused: dict[str, float] = {}
    per_offer_ranks: dict[str, dict[str, int]] = {}
    for oid in offer_ids:
        total = 0.0
        rank_summary: dict[str, int] = {}
        for ch_name, w_val in weight_map.items():
            if ch_name not in ranks_by_channel:
                continue
            rank_pos = ranks_by_channel[ch_name][oid]
            rank_summary[ch_name] = rank_pos
            total += w_val / float(safe_k + rank_pos)
        fused[oid] = round(total, 10)
        per_offer_ranks[oid] = rank_summary
    return fused, per_offer_ranks


def score_single_itinerary(
    itinerary: NormalizedItinerary,
    freshness_batch: RateFreshnessBatch,
    weights: ChannelWeights | None = None,
    rrf_k: int = DEFAULT_RRF_K,
    channel_scales: dict[str, float] | None = None,
) -> BookingScoreBatch:
    """Score one corporate travel request in complete isolation (batch invariant, TRAP-53)."""
    active_weights = weights or ChannelWeights()
    scales = channel_scales or {}
    prior_conv = itinerary.traveler_profile.historical_conversion_rate
    ips_rates = estimate_ips_debiased_hotel_rates(
        itinerary.traveler_profile.pit_bookings,
        prior_rate=prior_conv,
    )

    candidates = sorted(freshness_batch.fresh_candidates, key=lambda c: c.offer.offer_id)
    if not candidates:
        return BookingScoreBatch(
            request_id=itinerary.request.request_id,
            rate_revision=freshness_batch.rate_revision,
            rrf_k=rrf_k,
            scored_offers=(),
            ips_hotel_rates=ips_rates,
        )

    ips_map: dict[str, float] = {}
    fresh_map: dict[str, float] = {}
    value_map: dict[str, float] = {}
    rel_map: dict[str, float] = {}

    scale_ips = max(1e-9, float(scales.get("ips_conversion", 1.0)))
    scale_fresh = max(1e-9, float(scales.get("freshness", 1.0)))
    scale_value = max(1e-9, float(scales.get("rate_value", 1.0)))
    scale_rel = max(1e-9, float(scales.get("relevance", 1.0)))

    raw_features: dict[str, tuple[float, float, float]] = {}
    for cand in candidates:
        oid = cand.offer.offer_id
        ips_val = ips_rates.get(cand.offer.hotel_id, prior_conv)
        val_score = _compute_rate_value_score(cand, itinerary.grade_cap_cny)
        rel_score = _compute_relevance_score(cand, itinerary)
        raw_features[oid] = (ips_val, val_score, rel_score)

        ips_map[oid] = ips_val * scale_ips
        fresh_map[oid] = cand.freshness_score * scale_fresh
        value_map[oid] = val_score * scale_value
        rel_map[oid] = rel_score * scale_rel

    fused_scores, per_offer_ranks = fuse_channels_rrf(
        {
            "ips_conversion": ips_map,
            "freshness": fresh_map,
            "rate_value": value_map,
            "relevance": rel_map,
        },
        weights=active_weights,
        rrf_k=rrf_k,
    )

    total_w = sum(active_weights.as_dict().values()) or 1.0
    max_possible_rrf = total_w / float(max(1, rrf_k) + 1)
    min_possible_rrf = total_w / float(max(1, rrf_k) + len(candidates))
    rrf_span = max(1e-9, max_possible_rrf - min_possible_rrf)

    scored: list[ScoredHotelOffer] = []
    for cand in candidates:
        oid = cand.offer.offer_id
        ips_val, val_score, rel_score = raw_features[oid]
        rrf_val = fused_scores[oid]
        norm_rrf = (rrf_val - min_possible_rrf) / rrf_span
        raw_logit = round(
            -1.45 + 3.20 * norm_rrf + 1.35 * ips_val + 0.65 * cand.freshness_score,
            6,
        )
        scored.append(
            ScoredHotelOffer(
                candidate=cand,
                ips_debiased_conv=round(ips_val, 6),
                rate_value_score=val_score,
                relevance_score=rel_score,
                channel_ranks=per_offer_ranks[oid],
                rrf_score=rrf_val,
                raw_booking_logit=raw_logit,
            )
        )

    scored.sort(key=lambda item: (-item.rrf_score, item.candidate.offer.offer_id))
    return BookingScoreBatch(
        request_id=itinerary.request.request_id,
        rate_revision=freshness_batch.rate_revision,
        rrf_k=rrf_k,
        scored_offers=tuple(scored),
        ips_hotel_rates=ips_rates,
    )
