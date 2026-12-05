"""Half-open stay window parsing and Point-in-Time historical booking feature aggregation."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Iterable

from hotel_offer_rank.itinerary_norm.contracts import (
    BookingRecord,
    StayNightSpan,
    TravelerHistoryProfile,
)

DEFAULT_PRIOR_CONVERSION = 0.28
DEFAULT_FALLBACK_CAP_CNY = 550.0


def parse_iso_date(value: str) -> date:
    cleaned = value.strip()
    if "T" in cleaned:
        cleaned = cleaned.split("T", 1)[0]
    return date.fromisoformat(cleaned)


def parse_utc_timestamp(value: str) -> datetime:
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def expand_half_open_stay_nights(check_in: str, check_out: str) -> tuple[list[StayNightSpan], list[str]]:
    """Expand [check_in, check_out) into non-overlapping half-open nightly intervals.

    Adjacent stays where stay_a.check_out == stay_b.check_in share zero nights (TRAP-23).
    """
    issues: list[str] = []
    try:
        start_day = parse_iso_date(check_in)
        end_day = parse_iso_date(check_out)
    except ValueError as exc:
        return [], [f"invalid_stay_date:{exc}"]

    if end_day <= start_day:
        issues.append("non_positive_stay_window")
        return [], issues

    total_days = (end_day - start_day).days
    if total_days > 60:
        issues.append("stay_window_exceeds_corporate_limit")

    spans: list[StayNightSpan] = []
    for idx in range(total_days):
        night_begin = start_day + timedelta(days=idx)
        night_finish = night_begin + timedelta(days=1)
        spans.append(
            StayNightSpan(
                night_start=night_begin.isoformat(),
                night_end=night_finish.isoformat(),
                ordinal_index=idx,
            )
        )
    return spans, issues


def intervals_overlap_half_open(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
    """Return True iff half-open intervals [start_a, end_a) and [start_b, end_b) intersect."""
    sa = parse_iso_date(start_a)
    ea = parse_iso_date(end_a)
    sb = parse_iso_date(start_b)
    eb = parse_iso_date(end_b)
    if ea <= sa or eb <= sb:
        return False
    return sa < eb and sb < ea


def validity_covers_stay_half_open(
    valid_from: str,
    valid_until: str,
    check_in: str,
    check_out: str,
) -> bool:
    """Verify quote validity [valid_from, valid_until) covers every night in [check_in, check_out)."""
    vf = parse_iso_date(valid_from)
    vu = parse_iso_date(valid_until)
    ci = parse_iso_date(check_in)
    co = parse_iso_date(check_out)
    if co <= ci or vu <= vf:
        return False
    return vf <= ci and co <= vu


def resolve_grade_cap_cny(
    grade_caps_cny: dict[str, dict[str, float]],
    city_tier: str,
    employee_grade: str,
) -> tuple[float, list[str]]:
    tier_map = grade_caps_cny.get(city_tier)
    if not tier_map:
        return DEFAULT_FALLBACK_CAP_CNY, [f"unknown_city_tier:{city_tier}"]
    cap = tier_map.get(employee_grade)
    if cap is None:
        fallback = min(tier_map.values()) if tier_map else DEFAULT_FALLBACK_CAP_CNY
        return float(fallback), [f"unknown_employee_grade:{employee_grade}"]
    return float(cap), []


def build_pit_traveler_profile(
    traveler_id: str,
    request_ts: str,
    booking_records: Iterable[BookingRecord],
    prior_conversion: float = DEFAULT_PRIOR_CONVERSION,
    prior_weight: float = 2.0,
) -> TravelerHistoryProfile:
    """Compute strictly Point-in-Time traveler features as of request_ts (TRAP-42).

    Any booking with booked_at > request_ts is discarded before feature aggregation so
    mutations to future booking logs never leak into the current search request.
    """
    cutoff = parse_utc_timestamp(request_ts)
    pit_all: list[BookingRecord] = []
    traveler_pit: list[BookingRecord] = []
    future_excluded = 0

    for rec in booking_records:
        rec_ts = parse_utc_timestamp(rec.booked_at)
        if rec_ts > cutoff:
            future_excluded += 1
            continue
        pit_all.append(rec)
        if rec.traveler_id == traveler_id:
            traveler_pit.append(rec)

    pit_all.sort(key=lambda r: (r.booked_at, r.booking_id))
    traveler_pit.sort(key=lambda r: (r.booked_at, r.booking_id))

    if not traveler_pit:
        return TravelerHistoryProfile(
            traveler_id=traveler_id,
            cutoff_ts=request_ts,
            pit_record_count=0,
            future_records_excluded=future_excluded,
            historical_conversion_rate=round(prior_conversion, 6),
            avg_nightly_spend=0.0,
            hotel_repeat_counts={},
            preferred_room_types=(),
            pit_bookings=tuple(pit_all),
        )

    conversions = sum(r.converted for r in traveler_pit)
    total_obs = len(traveler_pit)
    smoothed_conv = (conversions + prior_weight * prior_conversion) / (total_obs + prior_weight)

    converted_rates = [r.nightly_rate for r in traveler_pit if r.converted > 0 and r.nightly_rate > 0]
    if converted_rates:
        avg_spend = sum(converted_rates) / len(converted_rates)
    else:
        positive_rates = [r.nightly_rate for r in traveler_pit if r.nightly_rate > 0]
        avg_spend = sum(positive_rates) / len(positive_rates) if positive_rates else 0.0

    hotel_counts: Counter[str] = Counter()
    room_counts: Counter[str] = Counter()
    for r in traveler_pit:
        if r.converted > 0:
            hotel_counts[r.hotel_id] += 1
            room_counts[r.room_type] += 1

    preferred_rooms = tuple(
        room for room, _ in sorted(room_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    )

    return TravelerHistoryProfile(
        traveler_id=traveler_id,
        cutoff_ts=request_ts,
        pit_record_count=total_obs,
        future_records_excluded=future_excluded,
        historical_conversion_rate=round(smoothed_conv, 6),
        avg_nightly_spend=round(avg_spend, 2),
        hotel_repeat_counts=dict(sorted(hotel_counts.items())),
        preferred_room_types=preferred_rooms,
        pit_bookings=tuple(pit_all),
    )
