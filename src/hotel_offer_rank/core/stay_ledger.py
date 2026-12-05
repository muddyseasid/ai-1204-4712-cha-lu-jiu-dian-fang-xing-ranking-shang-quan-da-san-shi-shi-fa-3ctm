"""SQLite WAL ledger for travel policy versions, rate inventory snapshots, booking logs, and receipts."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hotel_offer_rank.core.rate_monotonic import (
    LateRateDecision,
    PriceBackfillRecord,
    extract_new_agreement_marker,
    extract_price_backfill,
    parse_event_timestamp_or_min,
)


@dataclass(frozen=True)
class PolicyVersionRow:
    version_id: str
    policy_label: str
    created_at: str
    grade_caps_cny: dict[str, dict[str, float]]
    tier_slot_weights: dict[str, float]
    active: bool


@dataclass(frozen=True)
class PolicyRuleRow:
    rule_id: str
    version_id: str
    rule_type: str
    scope_type: str
    scope_value: str
    action: str
    priority: int
    cap_override: float | None
    reason: str
    newly_signed: bool = False
    signed_at: str | None = None


@dataclass(frozen=True)
class RateSnapshotRow:
    offer_id: str
    hotel_id: str
    hotel_name: str
    chain_group: str
    district: str
    room_type: str
    tier: str
    nightly_rate: float
    available_rooms: int
    valid_from: str
    valid_until: str
    observed_at: str
    quote_ttl_sec: int
    revision: int
    distance_km: float = 1.5
    commission_rate: float = 0.12
    base_relevance: float = 0.75
    agreement_status: str = ""
    agreement_signed_at: str | None = None
    backfill_flag: bool = False
    backfill_price: float | None = None


@dataclass(frozen=True)
class RateIngestionReport:
    """Outcome of one rate snapshot ingestion batch with monotonic arbitration."""

    rate_revision: int
    received: int
    state_applied: tuple[LateRateDecision, ...]
    late_state_suppressed: tuple[LateRateDecision, ...]
    price_backfills: tuple[PriceBackfillRecord, ...]
    resolved_offer_count: int = 0


@dataclass(frozen=True)
class BookingLogRow:
    booking_id: str
    traveler_id: str
    hotel_id: str
    room_type: str
    booked_at: str
    stayed_nights: int
    converted: int
    impression_rank: int
    nightly_rate: float


@dataclass(frozen=True)
class ReconciliationRow:
    receipt_id: str
    request_id: str
    itinerary_key: str
    policy_version: str
    rate_revision: int
    total_slots: int
    allocated_slots: int
    ood_rejected: int
    stale_dropped: int
    quota_conserved: bool
    digest: str
    payload: dict[str, Any]
    recorded_at: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class StayLedger:
    """Thread-safe SQLite WAL repository coordinating state propagation across ranking modules."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._init_schema()

    def _configure_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

    def _init_schema(self) -> None:
        ddl = """
        CREATE TABLE IF NOT EXISTS policy_versions (
            version_id TEXT PRIMARY KEY,
            policy_label TEXT NOT NULL,
            created_at TEXT NOT NULL,
            grade_caps_json TEXT NOT NULL,
            tier_weights_json TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS policy_rules (
            rule_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            rule_type TEXT NOT NULL,
            scope_type TEXT NOT NULL,
            scope_value TEXT NOT NULL,
            action TEXT NOT NULL,
            priority INTEGER NOT NULL,
            cap_override REAL,
            reason TEXT NOT NULL,
            newly_signed INTEGER NOT NULL DEFAULT 0,
            signed_at TEXT,
            PRIMARY KEY (version_id, rule_id),
            FOREIGN KEY (version_id) REFERENCES policy_versions(version_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS rate_inventory (
            snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
            offer_id TEXT NOT NULL,
            hotel_id TEXT NOT NULL,
            hotel_name TEXT NOT NULL,
            chain_group TEXT NOT NULL,
            district TEXT NOT NULL,
            room_type TEXT NOT NULL,
            tier TEXT NOT NULL,
            nightly_rate REAL NOT NULL,
            available_rooms INTEGER NOT NULL,
            valid_from TEXT NOT NULL,
            valid_until TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            quote_ttl_sec INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            distance_km REAL NOT NULL DEFAULT 1.5,
            commission_rate REAL NOT NULL DEFAULT 0.12,
            base_relevance REAL NOT NULL DEFAULT 0.75,
            agreement_status TEXT NOT NULL DEFAULT '',
            agreement_signed_at TEXT,
            backfill_flag INTEGER NOT NULL DEFAULT 0,
            backfill_price REAL
        );

        CREATE INDEX IF NOT EXISTS idx_rate_inventory_offer_rev
            ON rate_inventory(offer_id, revision DESC, snapshot_id DESC);

        CREATE TABLE IF NOT EXISTS rate_price_backfills (
            backfill_id INTEGER PRIMARY KEY AUTOINCREMENT,
            offer_id TEXT NOT NULL,
            snapshot_id INTEGER,
            revision INTEGER NOT NULL,
            source_observed_at TEXT NOT NULL,
            backfilled_rate REAL NOT NULL,
            marker TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_rate_price_backfill_offer
            ON rate_price_backfills(offer_id, backfill_id DESC);

        CREATE TABLE IF NOT EXISTS booking_history (
            booking_id TEXT PRIMARY KEY,
            traveler_id TEXT NOT NULL,
            hotel_id TEXT NOT NULL,
            room_type TEXT NOT NULL,
            booked_at TEXT NOT NULL,
            stayed_nights INTEGER NOT NULL,
            converted INTEGER NOT NULL,
            impression_rank INTEGER NOT NULL,
            nightly_rate REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_booking_history_pit
            ON booking_history(booked_at, traveler_id, hotel_id);

        CREATE TABLE IF NOT EXISTS reconciliation_receipts (
            receipt_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL,
            itinerary_key TEXT NOT NULL,
            policy_version TEXT NOT NULL,
            rate_revision INTEGER NOT NULL,
            total_slots INTEGER NOT NULL,
            allocated_slots INTEGER NOT NULL,
            ood_rejected INTEGER NOT NULL,
            stale_dropped INTEGER NOT NULL,
            quota_conserved INTEGER NOT NULL,
            digest TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_reconcile_itinerary_time
            ON reconciliation_receipts(itinerary_key, recorded_at DESC);
        """
        with self._lock:
            self._conn.executescript(ddl)
            self._migrate_schema_columns()
            self._conn.commit()

    def _migrate_schema_columns(self) -> None:
        """Add monotonic/backfill/cold-signal columns to databases from older snapshots."""
        rate_columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(rate_inventory);").fetchall()
        }
        rate_additions = {
            "agreement_status": "TEXT NOT NULL DEFAULT ''",
            "agreement_signed_at": "TEXT",
            "backfill_flag": "INTEGER NOT NULL DEFAULT 0",
            "backfill_price": "REAL",
        }
        for column, declaration in rate_additions.items():
            if column not in rate_columns:
                self._conn.execute(
                    f"ALTER TABLE rate_inventory ADD COLUMN {column} {declaration};"
                )

        rule_columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(policy_rules);").fetchall()
        }
        rule_additions = {
            "newly_signed": "INTEGER NOT NULL DEFAULT 0",
            "signed_at": "TEXT",
        }
        for column, declaration in rule_additions.items():
            if column not in rule_columns:
                self._conn.execute(
                    f"ALTER TABLE policy_rules ADD COLUMN {column} {declaration};"
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]) if row else "unknown"

    def publish_policy_version(
        self,
        version_id: str,
        policy_label: str,
        grade_caps_cny: dict[str, dict[str, float]],
        tier_slot_weights: dict[str, float],
        rules: list[dict[str, Any]],
        created_at: str | None = None,
        activate: bool = True,
    ) -> PolicyVersionRow:
        ts = created_at or _utc_now_iso()
        with self._lock:
            if activate:
                self._conn.execute("UPDATE policy_versions SET active = 0;")
            self._conn.execute(
                """
                INSERT OR REPLACE INTO policy_versions
                    (version_id, policy_label, created_at, grade_caps_json, tier_weights_json, active)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id,
                    policy_label,
                    ts,
                    json.dumps(grade_caps_cny, ensure_ascii=False, sort_keys=True),
                    json.dumps(tier_slot_weights, ensure_ascii=False, sort_keys=True),
                    1 if activate else 0,
                ),
            )
            self._conn.execute("DELETE FROM policy_rules WHERE version_id = ?;", (version_id,))
            for rule in rules:
                rule_type = str(rule["rule_type"])
                newly_signed = bool(
                    rule.get("newly_signed")
                    or rule.get("new_agreement")
                    or rule.get("is_new_agreement")
                    or rule.get("new_contract")
                    or rule_type.lower() in {"new_agreement", "new_contract", "agreement_onboarding", "new_partner"}
                )
                signed_at = rule.get("signed_at") or rule.get("agreement_signed_at") or rule.get("contract_signed_at")
                self._conn.execute(
                    """
                    INSERT INTO policy_rules
                        (rule_id, version_id, rule_type, scope_type, scope_value, action, priority,
                         cap_override, reason, newly_signed, signed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(rule["rule_id"]),
                        version_id,
                        rule_type,
                        str(rule["scope_type"]),
                        str(rule["scope_value"]),
                        str(rule["action"]),
                        int(rule["priority"]),
                        None if rule.get("cap_override") is None else float(rule["cap_override"]),
                        str(rule.get("reason", "")),
                        1 if newly_signed else 0,
                        str(signed_at) if signed_at is not None else None,
                    ),
                )
            self._conn.commit()
        return PolicyVersionRow(
            version_id=version_id,
            policy_label=policy_label,
            created_at=ts,
            grade_caps_cny=grade_caps_cny,
            tier_slot_weights=tier_slot_weights,
            active=activate,
        )

    def get_active_policy(self) -> tuple[PolicyVersionRow, list[PolicyRuleRow]] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM policy_versions WHERE active = 1 ORDER BY created_at DESC LIMIT 1;"
            ).fetchone()
            if row is None:
                return None
            version = PolicyVersionRow(
                version_id=str(row["version_id"]),
                policy_label=str(row["policy_label"]),
                created_at=str(row["created_at"]),
                grade_caps_cny=json.loads(row["grade_caps_json"]),
                tier_slot_weights=json.loads(row["tier_weights_json"]),
                active=bool(row["active"]),
            )
            rule_rows = self._conn.execute(
                "SELECT * FROM policy_rules WHERE version_id = ? ORDER BY rule_id ASC;",
                (version.version_id,),
            ).fetchall()
            rules = [
                PolicyRuleRow(
                    rule_id=str(r["rule_id"]),
                    version_id=str(r["version_id"]),
                    rule_type=str(r["rule_type"]),
                    scope_type=str(r["scope_type"]),
                    scope_value=str(r["scope_value"]),
                    action=str(r["action"]),
                    priority=int(r["priority"]),
                    cap_override=None if r["cap_override"] is None else float(r["cap_override"]),
                    reason=str(r["reason"]),
                    newly_signed=bool(int(r["newly_signed"])) if "newly_signed" in r.keys() else False,
                    signed_at=None if "signed_at" not in r.keys() or r["signed_at"] is None else str(r["signed_at"]),
                )
                for r in rule_rows
            ]
            return version, rules

    def get_current_rate_revision(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(revision), 0) AS rev FROM rate_inventory;").fetchone()
            return int(row["rev"]) if row else 0

    def upsert_rate_snapshots(
        self,
        offers: list[dict[str, Any]],
        bump_revision: bool = True,
    ) -> int:
        """Append rate snapshots and apply event-time monotonic arbitration.

        Backward-compatible return of the batch revision; richer arbitration
        outcome is available via :meth:`ingest_rate_snapshots`.
        """
        return self.ingest_rate_snapshots(offers, bump_revision=bump_revision).rate_revision

    def ingest_rate_snapshots(
        self,
        offers: list[dict[str, Any]],
        bump_revision: bool = True,
        request_ts: str | None = None,
    ) -> RateIngestionReport:
        """Persist every raw packet (append-only audit) and arbitrate state order.

        Room-state monotonicity is judged by observed event time: a packet older
        than the offer's current effective event time is recorded but flagged
        ``late_state_suppressed`` so it can never roll the effective state back
        (a late old packet cannot resurrect a newer sold-out state). Packets
        carrying a backfilled price are additionally captured in
        ``rate_price_backfills`` so the supplementary price is not lost.
        """
        state_applied: list[LateRateDecision] = []
        late_suppressed: list[LateRateDecision] = []
        backfills: list[PriceBackfillRecord] = []

        with self._lock:
            current = self.get_current_rate_revision()
            next_rev = current + 1 if bump_revision or current == 0 else current

            # Current effective event time per offer across ALL persisted rows
            # (the effective state is the event-latest row, not the last write).
            effective_event: dict[str, datetime] = {}
            for row in self._conn.execute(
                "SELECT offer_id, observed_at FROM rate_inventory;"
            ).fetchall():
                oid = str(row["offer_id"])
                event_dt = parse_event_timestamp_or_min(row["observed_at"])
                if oid not in effective_event or event_dt > effective_event[oid]:
                    effective_event[oid] = event_dt

            for item in offers:
                offer_id = str(item["offer_id"])
                hotel_id = str(item["hotel_id"])
                observed_at = str(item["observed_at"])
                event_dt = parse_event_timestamp_or_min(observed_at)

                backfill_rate, backfill_marker = extract_price_backfill(item)
                is_new_agreement, signed_at, agreement_marker = extract_new_agreement_marker(
                    item, request_ts=request_ts
                )
                agreement_status = str(
                    item.get("agreement_status")
                    or item.get("contract_status")
                    or item.get("partner_status")
                    or ("new" if is_new_agreement else "")
                )

                cursor = self._conn.execute(
                    """
                    INSERT INTO rate_inventory (
                        offer_id, hotel_id, hotel_name, chain_group, district, room_type, tier,
                        nightly_rate, available_rooms, valid_from, valid_until, observed_at,
                        quote_ttl_sec, revision, distance_km, commission_rate, base_relevance,
                        agreement_status, agreement_signed_at, backfill_flag, backfill_price
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        offer_id,
                        hotel_id,
                        str(item["hotel_name"]),
                        str(item["chain_group"]),
                        str(item["district"]),
                        str(item["room_type"]),
                        str(item["tier"]),
                        float(item["nightly_rate"]),
                        int(item["available_rooms"]),
                        str(item["valid_from"]),
                        str(item["valid_until"]),
                        observed_at,
                        int(item.get("quote_ttl_sec", 900)),
                        next_rev,
                        float(item.get("distance_km", 1.5)),
                        float(item.get("commission_rate", 0.12)),
                        float(item.get("base_relevance", 0.75)),
                        agreement_status,
                        signed_at,
                        1 if backfill_marker else 0,
                        backfill_rate,
                    ),
                )
                snapshot_id = int(cursor.lastrowid or 0)

                previous_event = effective_event.get(offer_id)
                is_late = previous_event is not None and event_dt < previous_event
                effective_observed = observed_at
                if is_late:
                    # Report the current effective event timestamp as stored on
                    # the event-latest row (resolved below at read time).
                    eff_row = self._conn.execute(
                        """
                        SELECT observed_at FROM rate_inventory
                        WHERE offer_id = ?
                        ORDER BY observed_at DESC, snapshot_id DESC LIMIT 1;
                        """,
                        (offer_id,),
                    ).fetchone()
                    if eff_row is not None:
                        effective_observed = str(eff_row["observed_at"])
                    decision = LateRateDecision(
                        offer_id=offer_id,
                        hotel_id=hotel_id,
                        late_observed_at=observed_at,
                        effective_observed_at=effective_observed,
                        action="late_state_suppressed",
                        backfill_rate=backfill_rate,
                        marker=backfill_marker or agreement_marker,
                    )
                    late_suppressed.append(decision)
                else:
                    effective_event[offer_id] = event_dt
                    state_applied.append(
                        LateRateDecision(
                            offer_id=offer_id,
                            hotel_id=hotel_id,
                            late_observed_at=observed_at,
                            effective_observed_at=observed_at,
                            action="state_applied",
                            backfill_rate=backfill_rate,
                            marker=backfill_marker or agreement_marker,
                        )
                    )

                if backfill_marker:
                    bf_record = PriceBackfillRecord(
                        offer_id=offer_id,
                        source_observed_at=observed_at,
                        backfilled_rate=float(backfill_rate if backfill_rate is not None else item["nightly_rate"]),
                        marker=backfill_marker,
                        snapshot_id=snapshot_id,
                    )
                    backfills.append(bf_record)
                    self._conn.execute(
                        """
                        INSERT INTO rate_price_backfills (
                            offer_id, snapshot_id, revision, source_observed_at,
                            backfilled_rate, marker, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            offer_id,
                            snapshot_id,
                            next_rev,
                            observed_at,
                            bf_record.backfilled_rate,
                            backfill_marker,
                            _utc_now_iso(),
                        ),
                    )
            self._conn.commit()

        _rev, resolved, _read_events, read_backfills = self.resolve_monotonic_rate_state()
        return RateIngestionReport(
            rate_revision=next_rev,
            received=len(offers),
            state_applied=tuple(state_applied),
            late_state_suppressed=tuple(late_suppressed),
            price_backfills=tuple(backfills) if backfills else read_backfills,
            resolved_offer_count=len(resolved),
        )

    def resolve_monotonic_rate_state(
        self,
    ) -> tuple[int, list[RateSnapshotRow], list[LateRateDecision], tuple[PriceBackfillRecord, ...]]:
        """Resolve one effective snapshot per offer by event time (TRAP: late order).

        Selection key is ``(observed_at event time, snapshot_id)`` descending:
        the newest observed event wins state, with write id as deterministic
        tie-break for equal event timestamps. Price supplements from late
        packets are overlaid onto the effective row's rate without touching
        availability state.
        """
        with self._lock:
            rev = self.get_current_rate_revision()
            rows = self._conn.execute(
                "SELECT * FROM rate_inventory ORDER BY snapshot_id ASC;"
            ).fetchall()

            groups: dict[str, list[sqlite3.Row]] = {}
            for row in rows:
                groups.setdefault(str(row["offer_id"]), []).append(row)

            backfill_rows = self._conn.execute(
                """
                SELECT * FROM rate_price_backfills
                ORDER BY backfill_id ASC;
                """
            ).fetchall()
            latest_backfill: dict[str, sqlite3.Row] = {}
            all_backfills: list[PriceBackfillRecord] = []
            for bf in backfill_rows:
                offer_id = str(bf["offer_id"])
                latest_backfill[offer_id] = bf
                all_backfills.append(
                    PriceBackfillRecord(
                        offer_id=offer_id,
                        source_observed_at=str(bf["source_observed_at"]),
                        backfilled_rate=float(bf["backfilled_rate"]),
                        marker=str(bf["marker"]),
                        snapshot_id=None if bf["snapshot_id"] is None else int(bf["snapshot_id"]),
                    )
                )

            snapshots: list[RateSnapshotRow] = []
            events: list[LateRateDecision] = []
            for offer_id in sorted(groups):
                group = groups[offer_id]
                chosen = max(
                    group,
                    key=lambda r: (parse_event_timestamp_or_min(r["observed_at"]), int(r["snapshot_id"])),
                )
                snapshot = self._row_to_rate_snapshot(chosen)

                bf = latest_backfill.get(offer_id)
                if bf is not None:
                    overlay_rate = float(bf["backfilled_rate"])
                    if abs(overlay_rate - snapshot.nightly_rate) > 1e-9:
                        snapshot = replace(snapshot, nightly_rate=round(overlay_rate, 6))
                        events.append(
                            LateRateDecision(
                                offer_id=offer_id,
                                hotel_id=snapshot.hotel_id,
                                late_observed_at=str(bf["source_observed_at"]),
                                effective_observed_at=snapshot.observed_at,
                                action="price_backfill_merged",
                                backfill_rate=overlay_rate,
                                marker=str(bf["marker"]),
                            )
                        )

                chosen_event = parse_event_timestamp_or_min(chosen["observed_at"])
                for row in group:
                    if int(row["snapshot_id"]) == int(chosen["snapshot_id"]):
                        continue
                    row_event = parse_event_timestamp_or_min(row["observed_at"])
                    if row_event < chosen_event:
                        events.append(
                            LateRateDecision(
                                offer_id=offer_id,
                                hotel_id=str(row["hotel_id"]),
                                late_observed_at=str(row["observed_at"]),
                                effective_observed_at=str(chosen["observed_at"]),
                                action="late_state_suppressed",
                                backfill_rate=(
                                    None
                                    if row["backfill_price"] is None
                                    else float(row["backfill_price"])
                                ),
                                marker=(
                                    ""
                                    if not row["backfill_flag"]
                                    else str(row["backfill_price"] or "price_backfill")
                                ),
                            )
                        )
                snapshots.append(snapshot)

            return rev, snapshots, events, tuple(all_backfills)

    def list_latest_rate_snapshots(self) -> tuple[int, list[RateSnapshotRow]]:
        """Return event-time-monotonic effective snapshots (one row per offer)."""
        rev, snapshots, _events, _backfills = self.resolve_monotonic_rate_state()
        return rev, snapshots

    @staticmethod
    def _row_to_rate_snapshot(r: sqlite3.Row) -> RateSnapshotRow:
        keys = set(r.keys())
        return RateSnapshotRow(
            offer_id=str(r["offer_id"]),
            hotel_id=str(r["hotel_id"]),
            hotel_name=str(r["hotel_name"]),
            chain_group=str(r["chain_group"]),
            district=str(r["district"]),
            room_type=str(r["room_type"]),
            tier=str(r["tier"]),
            nightly_rate=float(r["nightly_rate"]),
            available_rooms=int(r["available_rooms"]),
            valid_from=str(r["valid_from"]),
            valid_until=str(r["valid_until"]),
            observed_at=str(r["observed_at"]),
            quote_ttl_sec=int(r["quote_ttl_sec"]),
            revision=int(r["revision"]),
            distance_km=float(r["distance_km"]),
            commission_rate=float(r["commission_rate"]),
            base_relevance=float(r["base_relevance"]),
            agreement_status=str(r["agreement_status"] if "agreement_status" in keys else ""),
            agreement_signed_at=(
                None if "agreement_signed_at" not in keys or r["agreement_signed_at"] is None
                else str(r["agreement_signed_at"])
            ),
            backfill_flag=bool(int(r["backfill_flag"])) if "backfill_flag" in keys else False,
            backfill_price=(
                None if "backfill_price" not in keys or r["backfill_price"] is None
                else float(r["backfill_price"])
            ),
        )

    def record_bookings(self, bookings: list[dict[str, Any]]) -> int:
        inserted = 0
        with self._lock:
            for item in bookings:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO booking_history (
                        booking_id, traveler_id, hotel_id, room_type, booked_at,
                        stayed_nights, converted, impression_rank, nightly_rate
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(item["booking_id"]),
                        str(item["traveler_id"]),
                        str(item["hotel_id"]),
                        str(item["room_type"]),
                        str(item["booked_at"]),
                        int(item.get("stayed_nights", 1)),
                        int(item.get("converted", 0)),
                        int(item.get("impression_rank", 1)),
                        float(item.get("nightly_rate", 0.0)),
                    ),
                )
                inserted += 1
            self._conn.commit()
        return inserted

    def list_bookings(self) -> list[BookingLogRow]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM booking_history ORDER BY booked_at ASC, booking_id ASC;"
            ).fetchall()
            return [
                BookingLogRow(
                    booking_id=str(r["booking_id"]),
                    traveler_id=str(r["traveler_id"]),
                    hotel_id=str(r["hotel_id"]),
                    room_type=str(r["room_type"]),
                    booked_at=str(r["booked_at"]),
                    stayed_nights=int(r["stayed_nights"]),
                    converted=int(r["converted"]),
                    impression_rank=int(r["impression_rank"]),
                    nightly_rate=float(r["nightly_rate"]),
                )
                for r in rows
            ]

    def save_reconciliation_receipt(self, receipt: ReconciliationRow) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO reconciliation_receipts (
                    receipt_id, request_id, itinerary_key, policy_version, rate_revision,
                    total_slots, allocated_slots, ood_rejected, stale_dropped,
                    quota_conserved, digest, payload_json, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.request_id,
                    receipt.itinerary_key,
                    receipt.policy_version,
                    receipt.rate_revision,
                    receipt.total_slots,
                    receipt.allocated_slots,
                    receipt.ood_rejected,
                    receipt.stale_dropped,
                    1 if receipt.quota_conserved else 0,
                    receipt.digest,
                    json.dumps(receipt.payload, ensure_ascii=False, sort_keys=True),
                    receipt.recorded_at,
                ),
            )
            self._conn.commit()

    def get_latest_receipt(self, itinerary_key: str | None = None) -> ReconciliationRow | None:
        with self._lock:
            if itinerary_key:
                row = self._conn.execute(
                    """
                    SELECT * FROM reconciliation_receipts
                    WHERE itinerary_key = ?
                    ORDER BY recorded_at DESC, rowid DESC LIMIT 1;
                    """,
                    (itinerary_key,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM reconciliation_receipts ORDER BY recorded_at DESC, rowid DESC LIMIT 1;"
                ).fetchone()
            if row is None:
                return None
            return self._row_to_receipt(row)

    def list_receipts(self, limit: int = 20) -> list[ReconciliationRow]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reconciliation_receipts ORDER BY recorded_at DESC, rowid DESC LIMIT ?;",
                (max(1, int(limit)),),
            ).fetchall()
            return [self._row_to_receipt(r) for r in rows]

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> ReconciliationRow:
        return ReconciliationRow(
            receipt_id=str(row["receipt_id"]),
            request_id=str(row["request_id"]),
            itinerary_key=str(row["itinerary_key"]),
            policy_version=str(row["policy_version"]),
            rate_revision=int(row["rate_revision"]),
            total_slots=int(row["total_slots"]),
            allocated_slots=int(row["allocated_slots"]),
            ood_rejected=int(row["ood_rejected"]),
            stale_dropped=int(row["stale_dropped"]),
            quota_conserved=bool(row["quota_conserved"]),
            digest=str(row["digest"]),
            payload=json.loads(row["payload_json"]),
            recorded_at=str(row["recorded_at"]),
        )

    def bootstrap_from_policy_file(self, policy_path: str | Path) -> PolicyVersionRow:
        raw = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        return self.publish_policy_version(
            version_id=str(raw["version_id"]),
            policy_label=str(raw["policy_label"]),
            grade_caps_cny=raw["grade_caps_cny"],
            tier_slot_weights=raw["tier_slot_weights"],
            rules=list(raw.get("rules", [])),
            created_at=str(raw.get("created_at") or _utc_now_iso()),
            activate=True,
        )

    def snapshot_summary(self) -> dict[str, Any]:
        active = self.get_active_policy()
        rev, offers = self.list_latest_rate_snapshots()
        receipts = self.list_receipts(limit=5)
        return {
            "journal_mode": self.journal_mode(),
            "active_policy_version": active[0].version_id if active else None,
            "active_rule_count": len(active[1]) if active else 0,
            "rate_revision": rev,
            "tracked_offers": len(offers),
            "recent_receipts": [asdict(r) for r in receipts],
        }
