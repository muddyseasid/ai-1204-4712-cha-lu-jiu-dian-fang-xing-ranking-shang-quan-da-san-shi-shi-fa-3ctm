"""Pure-stdlib ThreadingHTTPServer and request dispatcher for corporate hotel offer ranking."""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from hotel_offer_rank.cli import (
    bootstrap_ledger,
    default_policy_path,
    default_sample_path,
    execute_ranking_pipeline,
)
from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.stay_reconciler import StayReconcilerService

ROUTE_TABLE: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service health and active WAL ledger state"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API endpoints"},
    {"method": "GET", "path": "/api/policy/active", "summary": "Fetch active travel policy version and rules"},
    {"method": "POST", "path": "/api/policy/update", "summary": "Publish a new corporate travel policy version"},
    {"method": "POST", "path": "/api/rates/update", "summary": "Ingest real-time hotel room inventory/rate update"},
    {"method": "POST", "path": "/api/rank", "summary": "Execute hotel offer ranking, calibration, spread, and cap"},
    {"method": "GET", "path": "/api/reconcile/receipts", "summary": "List persisted stay reconciliation receipts"},
)


def dispatch_request(
    method: str,
    raw_path: str,
    body: dict[str, Any] | None,
    ledger: StayLedger,
) -> tuple[int, dict[str, Any]]:
    """Pure-Python HTTP route dispatcher shared by ThreadingHTTPServer and integration tests."""
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query)
    verb = method.upper()
    payload = body if isinstance(body, dict) else {}

    if verb == "GET" and path == "/healthz":
        return 200, {
            "status": "ok",
            "service": "hotel_offer_rank",
            "ledger": ledger.snapshot_summary(),
        }

    if verb == "GET" and path == "/routes":
        return 200, {"routes": list(ROUTE_TABLE)}

    if verb == "GET" and path == "/api/policy/active":
        active = ledger.get_active_policy()
        if active is None:
            return 404, {"error": "no_active_policy"}
        version_row, rules = active
        return 200, {
            "policy": asdict(version_row),
            "rules": [asdict(r) for r in rules],
        }

    if verb == "POST" and path == "/api/policy/update":
        required = ("version_id", "grade_caps_cny", "tier_slot_weights")
        missing = [k for k in required if k not in payload]
        if missing:
            return 400, {"error": "missing_fields", "missing": missing}
        version_row = ledger.publish_policy_version(
            version_id=str(payload["version_id"]),
            policy_label=str(payload.get("policy_label", payload["version_id"])),
            grade_caps_cny=payload["grade_caps_cny"],
            tier_slot_weights=payload["tier_slot_weights"],
            rules=list(payload.get("rules", [])),
            created_at=payload.get("created_at"),
            activate=True,
        )
        return 200, {
            "status": "updated",
            "policy": asdict(version_row),
            "rule_count": len(payload.get("rules", [])),
        }

    if verb == "POST" and path == "/api/rates/update":
        updates = payload.get("rate_updates")
        if not isinstance(updates, list) or not updates:
            return 400, {"error": "rate_updates_must_be_non_empty_list"}
        request_ts = None
        report = ledger.ingest_rate_snapshots(updates, bump_revision=True, request_ts=request_ts)
        return 200, {
            "status": "updated",
            "updated_count": len(updates),
            "rate_revision": report.rate_revision,
            "monotonic": {
                "state_applied": [asdict(e) for e in report.state_applied],
                "late_state_suppressed": [asdict(e) for e in report.late_state_suppressed],
                "price_backfills": [asdict(b) for b in report.price_backfills],
                "resolved_offer_count": report.resolved_offer_count,
            },
        }

    if verb == "POST" and path == "/api/rank":
        if "requests" in payload and isinstance(payload["requests"], list):
            results = [
                execute_ranking_pipeline(
                    ledger=ledger,
                    request_payload=item.get("request", item),
                    inline_offers=item.get("offers"),
                    inline_bookings=item.get("booking_history"),
                    validation_samples=item.get("calibration_validation"),
                    inline_rules=item.get("rules"),
                    persist_receipt=bool(payload.get("persist_receipt", True)),
                    cold_start_hotel_ids=item.get("cold_start_hotel_ids")
                    or item.get("new_agreement_hotel_ids"),
                )
                for item in payload["requests"]
            ]
            return 200, {"batch_size": len(results), "results": results}

        req_obj = payload.get("request")
        if not isinstance(req_obj, dict):
            return 400, {"error": "missing_request_object"}
        result = execute_ranking_pipeline(
            ledger=ledger,
            request_payload=req_obj,
            inline_offers=payload.get("offers"),
            inline_bookings=payload.get("booking_history"),
            validation_samples=payload.get("calibration_validation"),
            inline_rules=payload.get("rules"),
            persist_receipt=bool(payload.get("persist_receipt", True)),
            cold_start_hotel_ids=payload.get("cold_start_hotel_ids")
            or payload.get("new_agreement_hotel_ids")
            or req_obj.get("cold_start_hotel_ids")
            or req_obj.get("new_agreement_hotel_ids"),
        )
        return 200, result

    if verb == "GET" and path == "/api/reconcile/receipts":
        raw_limit = query.get("limit", ["10"])[0]
        try:
            limit = max(1, min(100, int(raw_limit)))
        except ValueError:
            limit = 10
        reconciler = StayReconcilerService(ledger=ledger)
        return 200, {"receipts": reconciler.recent_receipts(limit=limit)}

    return 404, {"error": "route_not_found", "method": verb, "path": path}


def make_handler(ledger: StayLedger) -> type[BaseHTTPRequestHandler]:
    class HotelOfferRankHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            status, data = dispatch_request("GET", self.path, None, ledger)
            self._send_json(status, data)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or "0")
            body_bytes = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed_body = json.loads(body_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": "invalid_json", "detail": str(exc)})
                return
            status, data = dispatch_request("POST", self.path, parsed_body, ledger)
            self._send_json(status, data)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    return HotelOfferRankHandler


def create_server(host: str, port: int, ledger: StayLedger) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(ledger))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hotel offer ranking HTTP API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default=os.environ.get("HOTEL_RANK_DB", ":memory:"))
    args = parser.parse_args(argv)

    ledger = StayLedger(args.db)
    bootstrap_ledger(
        ledger,
        policy_path=default_policy_path(),
        baseline_path=default_sample_path("baseline_hotel_offers.json"),
    )
    server = create_server(args.host, args.port, ledger)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        ledger.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
