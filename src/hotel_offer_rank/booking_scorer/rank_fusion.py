"""IPS exposure position debiasing, scale-invariant RRF fusion, and batch invariant scoring."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import timedelta
from typing import Iterable, Sequence

from hotel_offer_rank.booking_scorer.contracts import (
    BookingScoreBatch,
    ChannelWeights,
    ScoredHotelOffer,
)
from hotel_offer_rank.core.rate_monotonic import parse_event_timestamp_or_min
from hotel_offer_rank.itinerary_norm.contracts import BookingRecord, NormalizedItinerary
from hotel_offer_rank.rate_freshness.contracts import (
    FreshOfferCandidate,
    RawRoomOffer,
    RateFreshnessBatch,
)

DEFAULT_RRF_K = 60
DEFAULT_IPS_GAMMA = 0.85
MIN_PROPENSITY_FLOOR = 0.12

#: 房型级 IPS 键分隔符（酒店/房型标识均不含该组合）。
ROOM_TYPE_KEY_SEP = "::"

#: 新签零单协议酒店冷启探索通道权重（从既有四路等比让渡，总权重保持 1）。
COLD_START_EXPLORATION_WEIGHT = 0.18
#: 零观测冷启酒店的确定性乐观先验加成下限。
COLD_START_BASE_BONUS = 0.12
#: UCB 式不确定项系数与加成上限，保证探索信号有界、确定性、可验收。
COLD_START_UCB_C = 0.10
COLD_START_BONUS_CAP = 0.22
COLD_START_SIGNAL_SCORE = 1.0
NEW_AGREEMENT_STATUS_VALUES = frozenset(
    {
        "new",
        "newly_signed",
        "newly_signed_agreement",
        "new_contract",
        "newly_contracted",
        "onboarding",
        "cold_start",
        "signed_new",
    }
)
DEFAULT_NEW_AGREEMENT_WINDOW_DAYS = 180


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


def room_type_rate_key(hotel_id: str, room_type: str) -> str:
    """Composite key for hotel+room-type level debiased conversion."""
    return f"{hotel_id}{ROOM_TYPE_KEY_SEP}{room_type}"


def estimate_ips_debiased_room_type_rates(
    pit_bookings: Iterable[BookingRecord],
    prior_rate: float = 0.30,
    cell_prior_strength: float = 3.0,
    hotel_prior_strength: float = 2.5,
    gamma: float = DEFAULT_IPS_GAMMA,
    propensity_floor: float = MIN_PROPENSITY_FLOOR,
) -> dict[str, float]:
    """Room-type-granular SNIPS conversion with hierarchical shrinkage.

    Each ``(hotel_id, room_type)`` cell gets its own self-normalized IPS rate;
    sparse cells are shrunk toward the hotel-level IPS rate (which itself is
    shrunk toward the query prior), so a room type with few impressions does
    not get the same coarse hotel-wide value as a high-converting sibling room.
    """
    records = list(pit_bookings)
    hotel_rates = estimate_ips_debiased_hotel_rates(
        records,
        prior_rate=prior_rate,
        prior_strength=hotel_prior_strength,
        gamma=gamma,
        propensity_floor=propensity_floor,
    )

    cell_conv: dict[tuple[str, str], float] = defaultdict(float)
    cell_impr: dict[tuple[str, str], float] = defaultdict(float)
    for rec in records:
        prop = position_propensity(rec.impression_rank, gamma=gamma, floor=propensity_floor)
        inv_prop = 1.0 / prop
        key = (rec.hotel_id, rec.room_type)
        cell_impr[key] += inv_prop
        if rec.converted > 0:
            cell_conv[key] += inv_prop

    room_rates: dict[str, float] = {}
    for hotel_id, room_type in sorted(cell_impr):
        hotel_prior = hotel_rates.get(hotel_id, prior_rate)
        numerator = cell_conv[(hotel_id, room_type)] + cell_prior_strength * hotel_prior
        denominator = cell_impr[(hotel_id, room_type)] + cell_prior_strength
        room_rates[room_type_rate_key(hotel_id, room_type)] = round(
            max(0.0, min(1.0, numerator / denominator)), 6
        )
    return room_rates


def cold_start_exploration_bonus(
    total_observations: int,
    hotel_observations: int = 0,
    base_bonus: float = COLD_START_BASE_BONUS,
    ucb_c: float = COLD_START_UCB_C,
    cap: float = COLD_START_BONUS_CAP,
) -> float:
    """Deterministic UCB-style exploration bonus for zero-order new agreements."""
    uncertainty = math.sqrt(
        (math.log(max(1, int(total_observations)) + 1.0) + 1.0)
        / (max(0, int(hotel_observations)) + 1)
    )
    return round(min(cap, base_bonus + ucb_c * uncertainty), 6)


def _offer_is_new_agreement(
    offer: RawRoomOffer,
    request_ts: str | None,
    window_days: int = DEFAULT_NEW_AGREEMENT_WINDOW_DAYS,
) -> tuple[bool, str]:
    """Detect a newly signed agreement hotel from offer-carried markers."""
    if getattr(offer, "new_agreement", False):
        return True, "offer.new_agreement"
    status = str(getattr(offer, "agreement_status", "") or "").strip().lower()
    if status in NEW_AGREEMENT_STATUS_VALUES:
        return True, f"agreement_status={status}"
    signed_at = getattr(offer, "agreement_signed_at", None)
    if signed_at and request_ts:
        try:
            signed_dt = parse_event_timestamp_or_min(signed_at)
            request_dt = parse_event_timestamp_or_min(request_ts)
            age = request_dt - signed_dt
            if timedelta(0) <= age <= timedelta(days=max(0, int(window_days))):
                return True, "agreement_signed_within_window"
        except (TypeError, ValueError):
            pass
    return False, ""


def detect_cold_start_offers(
    candidates: Sequence[FreshOfferCandidate],
    pit_bookings: Sequence[BookingRecord],
    request_ts: str | None,
    explicit_hotel_ids: Iterable[str] | None = None,
) -> dict[str, dict[str, object]]:
    """Identify newly signed agreement hotels with zero PIT orders for exploration.

    Gate is hotel-level zero order history (``新签零单酒店``); explicit policy
    derived hotel ids and offer markers are both accepted as the new-agreement
    signal. Ordinary zero-order hotels without an agreement marker are NOT
    promoted, avoiding blanket exploration of the long tail.
    """
    booked_hotel_counts = Counter(rec.hotel_id for rec in pit_bookings)
    booked_hotels = set(booked_hotel_counts)
    explicit = {str(h) for h in (explicit_hotel_ids or ()) if str(h)}
    total_obs = len(list(pit_bookings))

    cold: dict[str, dict[str, object]] = {}
    for cand in candidates:
        offer = cand.offer
        marker_new, marker = _offer_is_new_agreement(offer, request_ts, DEFAULT_NEW_AGREEMENT_WINDOW_DAYS)
        is_new = marker_new or offer.hotel_id in explicit
        if not is_new:
            continue
        if offer.hotel_id in booked_hotels:
            # Already has observed demand: no cold-start exploration needed.
            continue
        bonus = cold_start_exploration_bonus(
            total_observations=total_obs,
            hotel_observations=booked_hotel_counts.get(offer.hotel_id, 0),
        )
        cold[offer.offer_id] = {
            "hotel_id": offer.hotel_id,
            "room_type": offer.room_type,
            "bonus": bonus,
            "marker": marker or "explicit_policy_rule",
        }
    return cold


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


def _derive_exploration_weights(
    base_weights: ChannelWeights,
    has_cold_start: bool,
) -> ChannelWeights:
    """Reserve a bounded RRF weight for the exploration channel.

    When cold-start offers exist and the caller did not explicitly configure
    ``cold_start_exploration``, reserve ``COLD_START_EXPLORATION_WEIGHT`` and
    scale the four legacy channels proportionally so total weight stays 1.
    """
    if not has_cold_start or base_weights.cold_start_exploration > 0.0:
        return base_weights
    base_map = base_weights.as_dict()
    legacy_sum = sum(base_map[name] for name in (
        "ips_conversion", "freshness", "rate_value", "relevance"
    ))
    explore_w = COLD_START_EXPLORATION_WEIGHT
    scale = (1.0 - explore_w) / legacy_sum if legacy_sum > 1e-12 else 1.0
    return ChannelWeights(
        ips_conversion=base_weights.ips_conversion * scale,
        freshness=base_weights.freshness * scale,
        rate_value=base_weights.rate_value * scale,
        relevance=base_weights.relevance * scale,
        cold_start_exploration=explore_w,
    )


def score_single_itinerary(
    itinerary: NormalizedItinerary,
    freshness_batch: RateFreshnessBatch,
    weights: ChannelWeights | None = None,
    rrf_k: int = DEFAULT_RRF_K,
    channel_scales: dict[str, float] | None = None,
    cold_start_hotel_ids: Iterable[str] | None = None,
) -> BookingScoreBatch:
    """Score one corporate travel request in complete isolation (batch invariant, TRAP-53)."""
    active_weights = weights or ChannelWeights()
    scales = channel_scales or {}
    prior_conv = itinerary.traveler_profile.historical_conversion_rate
    pit_bookings = itinerary.traveler_profile.pit_bookings

    # 酒店级 IPS 保留用于回退与审计；房型级分层 IPS 作为主去偏转化信号。
    ips_rates = estimate_ips_debiased_hotel_rates(
        pit_bookings,
        prior_rate=prior_conv,
    )
    room_type_rates = estimate_ips_debiased_room_type_rates(
        pit_bookings,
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
            ips_room_type_rates=room_type_rates,
        )

    cold_map = detect_cold_start_offers(
        candidates=candidates,
        pit_bookings=pit_bookings,
        request_ts=itinerary.request.request_ts,
        explicit_hotel_ids=cold_start_hotel_ids,
    )
    fusion_weights = _derive_exploration_weights(active_weights, has_cold_start=bool(cold_map))
    exploration_active = fusion_weights.cold_start_exploration > 0.0 and bool(cold_map)

    ips_map: dict[str, float] = {}
    fresh_map: dict[str, float] = {}
    value_map: dict[str, float] = {}
    rel_map: dict[str, float] = {}
    explore_map: dict[str, float] = {}

    scale_ips = max(1e-9, float(scales.get("ips_conversion", 1.0)))
    scale_fresh = max(1e-9, float(scales.get("freshness", 1.0)))
    scale_value = max(1e-9, float(scales.get("rate_value", 1.0)))
    scale_rel = max(1e-9, float(scales.get("relevance", 1.0)))

    raw_features: dict[str, tuple[float, float, float, float, bool, float]] = {}
    for cand in candidates:
        oid = cand.offer.offer_id
        offer = cand.offer
        room_key = room_type_rate_key(offer.hotel_id, offer.room_type)
        room_val = room_type_rates.get(room_key)
        hotel_val = ips_rates.get(offer.hotel_id)
        if room_val is not None:
            ips_val = room_val
            granularity = "room_type"
        elif hotel_val is not None:
            ips_val = hotel_val
            granularity = "hotel"
        else:
            ips_val = prior_conv
            granularity = "global_prior"

        cold_info = cold_map.get(oid)
        is_cold = cold_info is not None
        exploration_bonus = float(cold_info["bonus"]) if cold_info else 0.0
        # 探索只抬升融合通道中的排序信号，不篡改可审计的 IPS 去偏估计本身。
        scoring_ips = min(0.95, ips_val + exploration_bonus) if is_cold else ips_val
        exploration_signal = COLD_START_SIGNAL_SCORE if is_cold else 0.0

        val_score = _compute_rate_value_score(cand, itinerary.grade_cap_cny)
        rel_score = _compute_relevance_score(cand, itinerary)
        raw_features[oid] = (
            ips_val, val_score, rel_score, hotel_val if hotel_val is not None else prior_conv,
            is_cold, exploration_bonus,
        )

        ips_map[oid] = scoring_ips * scale_ips
        fresh_map[oid] = cand.freshness_score * scale_fresh
        value_map[oid] = val_score * scale_value
        rel_map[oid] = rel_score * scale_rel
        explore_map[oid] = exploration_signal

    channel_scores = {
        "ips_conversion": ips_map,
        "freshness": fresh_map,
        "rate_value": value_map,
        "relevance": rel_map,
    }
    if exploration_active:
        channel_scores["cold_start_exploration"] = explore_map

    fused_scores, per_offer_ranks = fuse_channels_rrf(
        channel_scores,
        weights=fusion_weights,
        rrf_k=rrf_k,
    )

    total_w = sum(fusion_weights.as_dict().values()) or 1.0
    max_possible_rrf = total_w / float(max(1, rrf_k) + 1)
    min_possible_rrf = total_w / float(max(1, rrf_k) + len(candidates))
    rrf_span = max(1e-9, max_possible_rrf - min_possible_rrf)

    cold_offer_ids = tuple(sorted(cold_map))
    cold_hotel_ids = tuple(sorted({str(info["hotel_id"]) for info in cold_map.values()}))

    scored: list[ScoredHotelOffer] = []
    for cand in candidates:
        oid = cand.offer.offer_id
        ips_val, val_score, rel_score, hotel_ips_val, is_cold, exploration_bonus = raw_features[oid]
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
                room_type_ips_conv=round(ips_val, 6),
                hotel_ips_conv=round(hotel_ips_val, 6),
                conversion_granularity="room_type" if room_type_rates.get(
                    room_type_rate_key(cand.offer.hotel_id, cand.offer.room_type)
                ) is not None else "hotel_or_prior",
                cold_start_exploration=is_cold,
                exploration_bonus=exploration_bonus,
                exploration_signal=COLD_START_SIGNAL_SCORE if is_cold else 0.0,
            )
        )

    scored.sort(key=lambda item: (-item.rrf_score, item.candidate.offer.offer_id))
    return BookingScoreBatch(
        request_id=itinerary.request.request_id,
        rate_revision=freshness_batch.rate_revision,
        rrf_k=rrf_k,
        scored_offers=tuple(scored),
        ips_hotel_rates=ips_rates,
        ips_room_type_rates=room_type_rates,
        cold_start_offer_ids=cold_offer_ids,
        cold_start_hotel_ids=cold_hotel_ids,
    )
