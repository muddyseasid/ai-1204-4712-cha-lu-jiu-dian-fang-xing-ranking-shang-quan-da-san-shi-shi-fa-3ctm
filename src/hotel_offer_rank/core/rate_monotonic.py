"""Event-time monotonicity helpers for out-of-order channel rate snapshots.

渠道晚到的旧房态记录按“写入序”覆盖最新状态是房态退化的根因：有效房态必须
以观测事件时间 ``observed_at`` 为准做单调裁决——事件时间更旧的迟到包不得回退
当前有效房态（旧包不能复活已被最新事件置为满房的状态）。但整包拒收会漏掉
迟到报价中携带的补录价格，因此本模块同时提供补录价格 / 新签协议标记的提取，
让价格补充可以脱离房态回退被保留下来。

本模块只依赖标准库，供 ``core.stay_ledger`` 入库裁决与
``rate_freshness`` 批内去重两条路径共用。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

#: 显式标记“本条为补录/订正价格”的字段名（布尔或真值）。
BACKFILL_FLAG_KEYS: tuple[str, ...] = (
    "price_backfill",
    "is_price_backfill",
    "price_correction",
    "rate_correction",
    "backfill",
    "is_backfill",
    "backfilled",
    "price_supplement_flag",
)

#: 显式携带补录价格数值的字段名（优先于包内 nightly_rate）。
BACKFILL_PRICE_KEYS: tuple[str, ...] = (
    "backfill_price",
    "backfilled_rate",
    "backfill_rate",
    "supplement_price",
    "price_supplement",
    "corrected_rate",
    "corrected_nightly_rate",
)

#: 显式标记“新签协议酒店 / 冷启对象”的布尔字段名。
NEW_AGREEMENT_FLAG_KEYS: tuple[str, ...] = (
    "new_agreement",
    "is_new_agreement",
    "newly_signed",
    "newly_signed_agreement",
    "new_contract",
    "newly_contracted",
    "cold_start",
    "is_cold_start",
    "is_new_partner",
)

#: 表示“新签 / 入驻冷启”的状态字符串取值。
NEW_AGREEMENT_STATUS_VALUES: frozenset[str] = frozenset(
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

AGREEMENT_STATUS_KEYS: tuple[str, ...] = (
    "agreement_status",
    "contract_status",
    "partner_status",
    "agreement_state",
)

AGREEMENT_SIGNED_KEYS: tuple[str, ...] = (
    "agreement_signed_at",
    "contract_signed_at",
    "signed_at",
    "agreement_signed_date",
    "signed_date",
)

#: 新签认定窗口：签约时间距请求时间不超过该天数即视为新签。
DEFAULT_NEW_AGREEMENT_WINDOW_DAYS = 180


def parse_event_timestamp(value: Any) -> datetime:
    """Parse an ISO-8601 event timestamp (trailing ``Z`` accepted) into UTC."""
    cleaned = str(value).strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_event_timestamp_or_min(value: Any) -> datetime:
    """Like :func:`parse_event_timestamp` but unparseable values sort oldest."""
    try:
        return parse_event_timestamp(value)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on", "t", "✓", "是"}
    return bool(value)


def _first_present(raw: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def extract_price_backfill(raw: Mapping[str, Any]) -> tuple[float | None, str]:
    """Extract a backfilled price from a raw rate-update item.

    Returns ``(backfill_rate, marker_key)``. The explicit numeric backfill
    field wins; a boolean backfill marker falls back to the packet's own
    ``nightly_rate`` (the late packet itself carries the supplementary price).
    Returns ``(None, "")`` when the packet is not a price supplement.
    """
    explicit = _first_present(raw, BACKFILL_PRICE_KEYS)
    if explicit is not None:
        try:
            return float(explicit), next(k for k in BACKFILL_PRICE_KEYS if raw.get(k) is not None)
        except (TypeError, ValueError):
            pass

    marker = _first_present(raw, BACKFILL_FLAG_KEYS)
    if marker is not None and is_truthy(marker):
        rate = raw.get("nightly_rate")
        if rate is not None:
            try:
                return float(rate), next(k for k in BACKFILL_FLAG_KEYS if is_truthy(raw.get(k)))
            except (TypeError, ValueError):
                return None, ""
        return None, next(k for k in BACKFILL_FLAG_KEYS if is_truthy(raw.get(k)))
    return None, ""


def extract_new_agreement_marker(
    raw: Mapping[str, Any],
    request_ts: str | None = None,
    window_days: int = DEFAULT_NEW_AGREEMENT_WINDOW_DAYS,
) -> tuple[bool, str | None, str]:
    """Detect whether a raw offer/rule item denotes a newly signed agreement hotel.

    Detection channels (any hit suffices): explicit boolean marker, an
    agreement/contract status in the "new" set, or a signing timestamp inside
    ``window_days`` before ``request_ts``.
    """
    status_key = next((k for k in AGREEMENT_STATUS_KEYS if raw.get(k) is not None), "")
    if status_key:
        status = str(raw[status_key]).strip().lower()
        if status in NEW_AGREEMENT_STATUS_VALUES:
            signed = _first_present(raw, AGREEMENT_SIGNED_KEYS)
            return True, (str(signed) if signed is not None else None), f"{status_key}={status}"

    flag_key = next((k for k in NEW_AGREEMENT_FLAG_KEYS if k in raw and is_truthy(raw[k])), "")
    if flag_key:
        signed = _first_present(raw, AGREEMENT_SIGNED_KEYS)
        return True, (str(signed) if signed is not None else None), flag_key

    signed_value = _first_present(raw, AGREEMENT_SIGNED_KEYS)
    if signed_value is not None and request_ts:
        try:
            signed_dt = parse_event_timestamp(signed_value)
            request_dt = parse_event_timestamp(request_ts)
            age = request_dt - signed_dt
            if timedelta(0) <= age <= timedelta(days=max(0, int(window_days))):
                return True, str(signed_value), "agreement_signed_within_window"
        except (TypeError, ValueError):
            pass
    return False, (str(signed_value) if signed_value is not None else None), ""


@dataclass(frozen=True)
class LateRateDecision:
    """Monotonic arbitration outcome for one persisted snapshot packet."""

    offer_id: str
    hotel_id: str
    late_observed_at: str
    effective_observed_at: str
    action: str  # state_applied | late_state_suppressed | price_backfill_merged
    backfill_rate: float | None = None
    marker: str = ""


@dataclass(frozen=True)
class PriceBackfillRecord:
    """A captured late-arriving supplementary price that must not be dropped."""

    offer_id: str
    source_observed_at: str
    backfilled_rate: float
    marker: str = ""
    snapshot_id: int | None = None
