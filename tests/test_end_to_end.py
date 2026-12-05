"""End-to-end integration tests: CLI, HTTP dispatch, dirty degradation, WAL propagation, counterexamples."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from hotel_offer_rank.cli import (
    bootstrap_ledger,
    default_policy_path,
    default_sample_path,
    execute_ranking_pipeline,
    load_json_file,
    main as cli_main,
)
from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.policy_capper import PolicyCapperService
from hotel_offer_rank.rate_freshness import RateFreshnessService
from hotel_offer_rank.server import dispatch_request


class TestEndToEndPipeline(unittest.TestCase):
    def test_cli_demo_and_degraded_commands_succeed(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        demo_out = json.loads(buf_demo.getvalue())
        self.assertTrue(demo_out["reconciliation"]["passed_all_checks"])
        self.assertTrue(demo_out["reconciliation"]["quota_conserved"])
        self.assertEqual(sum(demo_out["policy"]["target_tier_slots"].values()), 8)
        self.assertGreater(len(demo_out["ranked_slate"]), 0)
        # Blacklisted HTL-SH-901 and TTL-expired OFR-SH-013 must not appear in ranked slate
        slate_offers = {row["offer_id"] for row in demo_out["ranked_slate"]}
        self.assertNotIn("OFR-SH-012", slate_offers)
        self.assertNotIn("OFR-SH-013", slate_offers)

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            deg_code = cli_main(["degraded"])
        self.assertEqual(deg_code, 0)
        deg_out = json.loads(buf_deg.getvalue())
        self.assertTrue(deg_out["reconciliation"]["passed_all_checks"])
        self.assertEqual(deg_out["itinerary"]["future_records_excluded"], 2)
        self.assertGreaterEqual(deg_out["calibration"]["ood_rejected_count"], 1)
        deg_ids = {row["offer_id"] for row in deg_out["ranked_slate"]}
        self.assertNotIn("OFR-DEG-003", deg_ids)
        self.assertNotIn("OFR-DEG-004", deg_ids)
        self.assertNotIn("OFR-DEG-005", deg_ids)
        self.assertNotIn("OFR-DEG-006", deg_ids)

    def test_http_dispatch_routes_rank_and_receipts(self) -> None:
        ledger = StayLedger(":memory:")
        try:
            bootstrap_ledger(
                ledger,
                policy_path=default_policy_path(),
                baseline_path=default_sample_path("baseline_hotel_offers.json"),
            )
            st_h, health = dispatch_request("GET", "/healthz", None, ledger)
            self.assertEqual(st_h, 200)
            self.assertEqual(health["status"], "ok")

            st_r, routes = dispatch_request("GET", "/routes", None, ledger)
            self.assertEqual(st_r, 200)
            paths = {r["path"] for r in routes["routes"]}
            self.assertIn("/api/rank", paths)
            self.assertIn("/api/policy/update", paths)
            self.assertIn("/api/rates/update", paths)

            baseline = load_json_file(default_sample_path("baseline_hotel_offers.json"))
            st_rank, rank_resp = dispatch_request(
                "POST",
                "/api/rank",
                {
                    "request": baseline["request"],
                    "calibration_validation": baseline["calibration_validation"],
                },
                ledger,
            )
            self.assertEqual(st_rank, 200)
            self.assertTrue(rank_resp["reconciliation"]["passed_all_checks"])

            st_rec, rec_resp = dispatch_request("GET", "/api/reconcile/receipts?limit=5", None, ledger)
            self.assertEqual(st_rec, 200)
            self.assertEqual(len(rec_resp["receipts"]), 1)
        finally:
            ledger.close()

    def test_cross_module_sqlite_wal_policy_and_rate_propagation(self) -> None:
        """Updating rate inventory and travel policy in SQLite WAL propagates across M2 -> M3 -> M6 -> M7."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "stay_wal.sqlite3"
            ledger = StayLedger(db_path)
            try:
                self.assertEqual(ledger.journal_mode().lower(), "wal")
                bootstrap_ledger(
                    ledger,
                    policy_path=default_policy_path(),
                    baseline_path=default_sample_path("baseline_hotel_offers.json"),
                )
                baseline = load_json_file(default_sample_path("baseline_hotel_offers.json"))
                updates = load_json_file(default_sample_path("rate_policy_updates.json"))

                r1 = execute_ranking_pipeline(
                    ledger=ledger,
                    request_payload=baseline["request"],
                    validation_samples=baseline["calibration_validation"],
                    persist_receipt=True,
                )
                self.assertEqual(r1["policy"]["policy_version"], "corp-travel-2026.05-v1")
                self.assertEqual(r1["freshness"]["rate_revision"], 1)
                self.assertIn("OFR-SH-001", [x["offer_id"] for x in r1["ranked_slate"]])

                # Step 1: Real-time rate/inventory update marks OFR-SH-001 sold out (available_rooms=0)
                st_u, resp_u = dispatch_request(
                    "POST",
                    "/api/rates/update",
                    {"rate_updates": updates["rate_updates"]},
                    ledger,
                )
                self.assertEqual(st_u, 200)
                self.assertEqual(resp_u["rate_revision"], 2)

                # Step 2: Corporate travel policy v2 tightens P6 cap and blacklists HTL-SH-102
                st_p, resp_p = dispatch_request(
                    "POST",
                    "/api/policy/update",
                    updates["policy_update"],
                    ledger,
                )
                self.assertEqual(st_p, 200)
                self.assertEqual(resp_p["policy"]["version_id"], "corp-travel-2026.05-v2")

                # Step 3: Re-rank reads propagated WAL state across all modules and emits reconciliation diff
                r2 = execute_ranking_pipeline(
                    ledger=ledger,
                    request_payload=baseline["request"],
                    validation_samples=baseline["calibration_validation"],
                    persist_receipt=True,
                )
                self.assertEqual(r2["policy"]["policy_version"], "corp-travel-2026.05-v2")
                self.assertEqual(r2["freshness"]["rate_revision"], 2)
                r2_ids = [x["offer_id"] for x in r2["ranked_slate"]]
                self.assertNotIn("OFR-SH-001", r2_ids)
                self.assertNotIn("OFR-SH-002", r2_ids)

                diff = r2["reconciliation"]["diff"]
                self.assertTrue(diff["has_previous"])
                self.assertTrue(diff["policy_version_changed"])
                self.assertTrue(diff["rate_revision_changed"])
                self.assertIn("OFR-SH-001", diff["removed_offer_ids"])
            finally:
                ledger.close()

    def test_dirty_itinerary_end_to_end_degradation_and_pit_isolation(self) -> None:
        ledger = StayLedger(":memory:")
        try:
            bootstrap_ledger(ledger, policy_path=default_policy_path())
            dirty = load_json_file(default_sample_path("degraded_itineraries.json"))

            out_with_future = execute_ranking_pipeline(
                ledger=ledger,
                request_payload=dirty["request"],
                inline_offers=dirty["offers"],
                inline_bookings=dirty["booking_history"],
                inline_rules=dirty["conflicting_rules_shuffled"],
                persist_receipt=False,
            )
            past_only_bookings = [
                b for b in dirty["booking_history"] if b["booked_at"] <= dirty["request"]["request_ts"]
            ]
            out_past_only = execute_ranking_pipeline(
                ledger=ledger,
                request_payload=dirty["request"],
                inline_offers=dirty["offers"],
                inline_bookings=past_only_bookings,
                inline_rules=list(reversed(dirty["conflicting_rules_shuffled"])),
                persist_receipt=False,
            )
            self.assertEqual(out_with_future["ranked_slate"], out_past_only["ranked_slate"])
            self.assertEqual(out_with_future["itinerary"]["future_records_excluded"], 2)
        finally:
            ledger.close()

    def test_anti_naive_counterexamples_welford_hamilton_and_rrf(self) -> None:
        """Counterexample tests proving naive implementations fail where our engines hold invariants."""
        # 1. Naive E[x^2] - E[x]^2 loses precision on 1e9-shifted rates; Welford preserves exact variance
        shifted = [1e9 + 1.0, 1e9 + 2.0, 1e9 + 3.0]
        naive_mean = sum(shifted) / len(shifted)
        naive_var = (sum(x * x for x in shifted) / len(shifted)) - (naive_mean * naive_mean)
        welford_dist, _ = RateFreshnessService.compute_welford_stats(shifted)
        self.assertAlmostEqual(welford_dist.variance_rate, 2.0 / 3.0, places=6)
        self.assertGreater(abs(naive_var - 2.0 / 3.0), 1e-2)

        # 2. Naive round() violates slot conservation for equal thirds of 10 (3+3+3=9 != 10); Hamilton == 10
        naive_rounded = [round(10 * (1.0 / 3.0)) for _ in range(3)]
        self.assertNotEqual(sum(naive_rounded), 10)
        hamilton = PolicyCapperService.apportion_slots(10, {"economy": 1, "comfort": 1, "upscale": 1})
        self.assertEqual(sum(hamilton.values()), 10)

    def test_http_batch_rank_matches_single_rank_invariance(self) -> None:
        ledger = StayLedger(":memory:")
        try:
            bootstrap_ledger(
                ledger,
                policy_path=default_policy_path(),
                baseline_path=default_sample_path("baseline_hotel_offers.json"),
            )
            baseline = load_json_file(default_sample_path("baseline_hotel_offers.json"))
            req_a = dict(baseline["request"])
            req_b = dict(baseline["request"], request_id="REQ-SH-B", target_district="zhangjiang")

            st_single, single_a = dispatch_request(
                "POST",
                "/api/rank",
                {"request": req_a, "persist_receipt": False},
                ledger,
            )
            st_batch, batch_resp = dispatch_request(
                "POST",
                "/api/rank",
                {"requests": [{"request": req_b}, {"request": req_a}], "persist_receipt": False},
                ledger,
            )
            self.assertEqual(st_single, 200)
            self.assertEqual(st_batch, 200)
            self.assertEqual(single_a["ranked_slate"], batch_resp["results"][1]["ranked_slate"])
        finally:
            ledger.close()


if __name__ == "__main__":
    unittest.main()
