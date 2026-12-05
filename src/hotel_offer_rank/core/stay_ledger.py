"""SQLite WAL ledger for travel policy versions, rate inventory snapshots, booking logs, and receipts."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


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
            base_relevance REAL NOT NULL DEFAULT 0.75
        );

        CREATE INDEX IF NOT EXISTS idx_rate_inventory_offer_rev
            ON rate_inventory(offer_id, revision DESC, snapshot_id DESC);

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
            self._conn.commit()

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
                self._conn.execute(
                    """
                    INSERT INTO policy_rules
                        (rule_id, version_id, rule_type, scope_type, scope_value, action, priority, cap_override, reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(rule["rule_id"]),
                        version_id,
                        str(rule["rule_type"]),
                        str(rule["scope_type"]),
                        str(rule["scope_value"]),
                        str(rule["action"]),
                        int(rule["priority"]),
                        None if rule.get("cap_override") is None else float(rule["cap_override"]),
                        str(rule.get("reason", "")),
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
        with self._lock:
            current = self.get_current_rate_revision()
            next_rev = current + 1 if bump_revision or current == 0 else current
            for item in offers:
                self._conn.execute(
                    """
                    INSERT INTO rate_inventory (
                        offer_id, hotel_id, hotel_name, chain_group, district, room_type, tier,
                        nightly_rate, available_rooms, valid_from, valid_until, observed_at,
                        quote_ttl_sec, revision, distance_km, commission_rate, base_relevance
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(item["offer_id"]),
                        str(item["hotel_id"]),
                        str(item["hotel_name"]),
                        str(item["chain_group"]),
                        str(item["district"]),
                        str(item["room_type"]),
                        str(item["tier"]),
                        float(item["nightly_rate"]),
                        int(item["available_rooms"]),
                        str(item["valid_from"]),
                        str(item["valid_until"]),
                        str(item["observed_at"]),
                        int(item.get("quote_ttl_sec", 900)),
                        next_rev,
                        float(item.get("distance_km", 1.5)),
                        float(item.get("commission_rate", 0.12)),
                        float(item.get("base_relevance", 0.75)),
                    ),
                )
            self._conn.commit()
            return next_rev

    def list_latest_rate_snapshots(self) -> tuple[int, list[RateSnapshotRow]]:
        with self._lock:
            rev = self.get_current_rate_revision()
            rows = self._conn.execute(
                """
                SELECT r.*
                FROM rate_inventory r
                INNER JOIN (
                    SELECT offer_id, MAX(snapshot_id) AS max_id
                    FROM rate_inventory
                    GROUP BY offer_id
                ) latest
                ON r.offer_id = latest.offer_id AND r.snapshot_id = latest.max_id
                ORDER BY r.offer_id ASC;
                """
            ).fetchall()
            snapshots = [
                RateSnapshotRow(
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
                )
                for r in rows
            ]
            return rev, snapshots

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
