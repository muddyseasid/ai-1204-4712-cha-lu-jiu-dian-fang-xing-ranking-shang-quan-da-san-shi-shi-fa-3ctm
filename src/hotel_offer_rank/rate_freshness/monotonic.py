"""In-batch event-time monotonic resolution for inline offer payloads.

The ledger path resolves one effective snapshot per ``offer_id`` via
``StayLedger.resolve_monotonic_rate_state``. Search requests that carry inline
offers (CLI ``rank --input``, HTTP ``/api/rank`` with ``offers``) need the same
protection inside M2: when a payload contains both the newest event state and a
late old packet for the same offer, the event-latest row governs availability
while explicit backfilled prices are merged as price supplements.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from hotel_offer_rank.core.rate_monotonic import parse_event_timestamp_or_min
from hotel_offer_rank.rate_freshness.contracts import (
    LateRateEvent,
    PriceBackfill,
    RawRoomOffer,
)


def resolve_inline_offer_state(
    offers: Sequence[RawRoomOffer],
) -> tuple[list[RawRoomOffer], tuple[LateRateEvent, ...], tuple[PriceBackfill, ...]]:
    """Collapse duplicate offer packets by event time and merge backfill prices.

    Returns the resolved offers (one per ``offer_id``), monotonic arbitration
    events, and captured price-backfill records.
    """
    groups: dict[str, list[tuple[int, RawRoomOffer]]] = {}
    for index, offer in enumerate(offers):
        groups.setdefault(offer.offer_id, []).append((index, offer))

    resolved: list[RawRoomOffer] = []
    events: list[LateRateEvent] = []
    backfills: list[PriceBackfill] = []

    for offer_id in sorted(groups):
        entries = groups[offer_id]

        def state_key(entry: tuple[int, RawRoomOffer]) -> tuple[object, int]:
            index, offer = entry
            return (parse_event_timestamp_or_min(offer.observed_at), index)

        state_index, state_offer = max(entries, key=state_key)
        base = state_offer

        # Collect explicit price supplements; the latest-arriving marked packet
        # (largest list index mirrors write/arrival order) supplies the overlay.
        overlay_rate: float | None = None
        overlay_marker = ""
        overlay_index = -1
        overlay_source: RawRoomOffer | None = None
        for index, offer in entries:
            marker = ""
            bf_rate: float | None = None
            if offer.backfill_price is not None:
                bf_rate = float(offer.backfill_price)
                marker = "backfill_price"
            elif offer.price_backfill:
                bf_rate = float(offer.nightly_rate)
                marker = "price_backfill"
            if bf_rate is not None:
                backfills.append(
                    PriceBackfill(
                        offer_id=offer_id,
                        source_observed_at=offer.observed_at,
                        backfilled_rate=round(bf_rate, 6),
                        marker=marker,
                    )
                )
                if index > overlay_index:
                    overlay_index = index
                    overlay_rate = bf_rate
                    overlay_marker = marker
                    overlay_source = offer

        if overlay_rate is not None and abs(overlay_rate - base.nightly_rate) > 1e-9:
            base = replace(base, nightly_rate=round(float(overlay_rate), 6))
            events.append(
                LateRateEvent(
                    offer_id=offer_id,
                    hotel_id=base.hotel_id,
                    late_observed_at=overlay_source.observed_at if overlay_source else base.observed_at,
                    effective_observed_at=state_offer.observed_at,
                    action="price_backfill_merged",
                    price_backfill_rate=round(float(overlay_rate), 6),
                    marker=overlay_marker,
                )
            )

        state_event = parse_event_timestamp_or_min(state_offer.observed_at)
        for index, offer in entries:
            if index == state_index:
                continue
            offer_event = parse_event_timestamp_or_min(offer.observed_at)
            if offer_event < state_event:
                events.append(
                    LateRateEvent(
                        offer_id=offer_id,
                        hotel_id=offer.hotel_id,
                        late_observed_at=offer.observed_at,
                        effective_observed_at=state_offer.observed_at,
                        action="late_state_suppressed",
                        price_backfill_rate=(
                            round(float(offer.backfill_price), 6)
                            if offer.backfill_price is not None
                            else (round(float(offer.nightly_rate), 6) if offer.price_backfill else None)
                        ),
                        marker="price_backfill" if (offer.price_backfill or offer.backfill_price is not None) else "",
                    )
                )
            else:
                events.append(
                    LateRateEvent(
                        offer_id=offer_id,
                        hotel_id=offer.hotel_id,
                        late_observed_at=offer.observed_at,
                        effective_observed_at=state_offer.observed_at,
                        action="duplicate_event_kept_latest_write",
                    )
                )

        resolved.append(base)

    return resolved, tuple(events), tuple(backfills)
