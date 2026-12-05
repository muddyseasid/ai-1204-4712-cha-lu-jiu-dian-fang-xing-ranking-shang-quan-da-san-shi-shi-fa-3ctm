"""Data contracts for corporate travel policy tracking, quota conservation, and reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ReconciliationFinding:
    code: str
    severity: str
    message: str


@dataclass(frozen=True)
class ReconciliationDiff:
    has_previous: bool
    previous_receipt_id: str | None
    previous_policy_version: str | None
    current_policy_version: str
    policy_version_changed: bool
    previous_rate_revision: int | None
    current_rate_revision: int
    rate_revision_changed: bool
    added_offer_ids: tuple[str, ...] = ()
    removed_offer_ids: tuple[str, ...] = ()
    order_changed: bool = False


@dataclass(frozen=True)
class ReconciliationReceipt:
    receipt_id: str
    request_id: str
    itinerary_key: str
    policy_version: str
    rate_revision: int
    requested_total_slots: int
    allocated_slot_count: int
    target_tier_slots: dict[str, int]
    actual_tier_slots: dict[str, int]
    quota_conserved: bool
    stale_dropped_count: int
    ood_rejected_count: int
    policy_blocked_count: int
    passed_all_checks: bool
    findings: tuple[ReconciliationFinding, ...]
    diff: ReconciliationDiff
    allocated_offer_ids: tuple[str, ...]
    digest: str
    recorded_at: str
    metadata: dict[str, Any] = field(default_factory=dict)
