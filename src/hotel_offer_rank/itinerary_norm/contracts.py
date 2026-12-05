"""Data contracts for corporate travel itinerary normalization and Point-in-Time feature joins."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BookingRecord:
    booking_id: str
    traveler_id: str
    hotel_id: str
    room_type: str
    booked_at: str
    stayed_nights: int
    converted: int
    impression_rank: int
    nightly_rate: float

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "BookingRecord":
        return cls(
            booking_id=str(raw["booking_id"]),
            traveler_id=str(raw["traveler_id"]),
            hotel_id=str(raw["hotel_id"]),
            room_type=str(raw["room_type"]),
            booked_at=str(raw["booked_at"]),
            stayed_nights=max(1, int(raw.get("stayed_nights", 1))),
            converted=1 if int(raw.get("converted", 0)) > 0 else 0,
            impression_rank=max(1, int(raw.get("impression_rank", 1))),
            nightly_rate=float(raw.get("nightly_rate", 0.0)),
        )


@dataclass(frozen=True)
class ItineraryRequest:
    request_id: str
    traveler_id: str
    employee_grade: str
    city_code: str
    city_tier: str
    target_district: str
    check_in: str
    check_out: str
    rooms_needed: int
    requested_slots: int
    request_ts: str

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "ItineraryRequest":
        return cls(
            request_id=str(raw["request_id"]),
            traveler_id=str(raw["traveler_id"]),
            employee_grade=str(raw["employee_grade"]),
            city_code=str(raw.get("city_code", "SHA")),
            city_tier=str(raw.get("city_tier", "tier1")),
            target_district=str(raw.get("target_district", "")),
            check_in=str(raw["check_in"]),
            check_out=str(raw["check_out"]),
            rooms_needed=max(1, int(raw.get("rooms_needed", 1))),
            requested_slots=max(1, int(raw.get("requested_slots", 8))),
            request_ts=str(raw["request_ts"]),
        )


@dataclass(frozen=True)
class StayNightSpan:
    night_start: str
    night_end: str
    ordinal_index: int


@dataclass(frozen=True)
class TravelerHistoryProfile:
    traveler_id: str
    cutoff_ts: str
    pit_record_count: int
    future_records_excluded: int
    historical_conversion_rate: float
    avg_nightly_spend: float
    hotel_repeat_counts: dict[str, int] = field(default_factory=dict)
    preferred_room_types: tuple[str, ...] = ()
    pit_bookings: tuple[BookingRecord, ...] = ()


@dataclass(frozen=True)
class ItineraryDiagnostic:
    valid_stay_window: bool
    degraded_reasons: tuple[str, ...] = ()
    policy_version: str = "untracked"


@dataclass(frozen=True)
class NormalizedItinerary:
    request: ItineraryRequest
    itinerary_key: str
    night_spans: tuple[StayNightSpan, ...]
    nights_count: int
    grade_cap_cny: float
    traveler_profile: TravelerHistoryProfile
    diagnostic: ItineraryDiagnostic
