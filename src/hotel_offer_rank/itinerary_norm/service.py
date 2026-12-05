"""Service entry point for M1 itinerary normalization and Point-in-Time booking feature join."""

from __future__ import annotations

from typing import Iterable

from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.itinerary_norm.contracts import (
    BookingRecord,
    ItineraryDiagnostic,
    ItineraryRequest,
    NormalizedItinerary,
)
from hotel_offer_rank.itinerary_norm.stay_window import (
    build_pit_traveler_profile,
    expand_half_open_stay_nights,
    intervals_overlap_half_open,
    resolve_grade_cap_cny,
    validity_covers_stay_half_open,
)


class ItineraryNormService:
    """Normalizes corporate stay windows, grade travel caps, and PIT booking features."""

    def __init__(self, ledger: StayLedger | None = None) -> None:
        self._ledger = ledger

    def normalize(
        self,
        request: ItineraryRequest,
        booking_history: Iterable[BookingRecord] | None = None,
        grade_caps_override: dict[str, dict[str, float]] | None = None,
    ) -> NormalizedItinerary:
        spans, window_issues = expand_half_open_stay_nights(request.check_in, request.check_out)

        policy_version = "inline-override"
        grade_caps = grade_caps_override
        if grade_caps is None and self._ledger is not None:
            active = self._ledger.get_active_policy()
            if active is not None:
                policy_version = active[0].version_id
                grade_caps = active[0].grade_caps_cny
        if grade_caps is None:
            grade_caps = {}

        grade_cap, cap_issues = resolve_grade_cap_cny(
            grade_caps,
            city_tier=request.city_tier,
            employee_grade=request.employee_grade,
        )

        if booking_history is None and self._ledger is not None:
            rows = self._ledger.list_bookings()
            records = [
                BookingRecord(
                    booking_id=r.booking_id,
                    traveler_id=r.traveler_id,
                    hotel_id=r.hotel_id,
                    room_type=r.room_type,
                    booked_at=r.booked_at,
                    stayed_nights=r.stayed_nights,
                    converted=r.converted,
                    impression_rank=r.impression_rank,
                    nightly_rate=r.nightly_rate,
                )
                for r in rows
            ]
        else:
            records = list(booking_history or ())

        profile = build_pit_traveler_profile(
            traveler_id=request.traveler_id,
            request_ts=request.request_ts,
            booking_records=records,
        )

        degraded_reasons = tuple(window_issues + cap_issues)
        valid_window = len(spans) > 0 and "non_positive_stay_window" not in window_issues
        itinerary_key = (
            f"{request.traveler_id}:{request.city_code}:"
            f"{request.check_in}_{request.check_out}:{request.employee_grade}"
        )

        return NormalizedItinerary(
            request=request,
            itinerary_key=itinerary_key,
            night_spans=tuple(spans),
            nights_count=len(spans),
            grade_cap_cny=grade_cap,
            traveler_profile=profile,
            diagnostic=ItineraryDiagnostic(
                valid_stay_window=valid_window,
                degraded_reasons=degraded_reasons,
                policy_version=policy_version,
            ),
        )

    @staticmethod
    def check_stay_overlap(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
        return intervals_overlap_half_open(start_a, end_a, start_b, end_b)

    @staticmethod
    def check_quote_coverage(valid_from: str, valid_until: str, check_in: str, check_out: str) -> bool:
        return validity_covers_stay_half_open(valid_from, valid_until, check_in, check_out)
