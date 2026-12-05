"""Acceptance tests for the late-rate monotonicity, room-type IPS, and cold-start work.

对应任务验收要点（均经排序入口 ``execute_ranking_pipeline`` / HTTP 分发 / CLI rank 验证）：

1. 渠道晚到的旧房态记录不得凭写入序挤掉最新满房状态：房态入库依观测事件时间
   守单调性；迟到旧包不可复活满房；但含补录价格的迟到报价仍被捕获合并。
2. 去偏转化从酒店粗粒度细化到 ``(hotel_id, room_type)`` 房型粒度，稀疏房型
   向酒店级分层收缩。
3. 新签零单协议酒店不再全压平先验，触发确定性冷启探索并真正改变稀缺坑位下的
   入榜结果；无协议信号的普通零单酒店不被过度探索。
"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout

from hotel_offer_rank.booking_scorer import BookingScorerService
from hotel_offer_rank.cli import (
    bootstrap_ledger,
    default_policy_path,
    default_sample_path,
    execute_ranking_pipeline,
    load_json_file,
    main as cli_main,
)
from hotel_offer_rank.core.stay_ledger import StayLedger
from hotel_offer_rank.itinerary_norm import BookingRecord
from hotel_offer_rank.server import dispatch_request


def _mono_request() -> dict:
    return {
        "request_id": "REQ-MONO-ACCEPT",
        "traveler_id": "EMP-MONO-1",
        "employee_grade": "P6",
        "city_code": "SHA",
        "city_tier": "tier1",
        "target_district": "lujiazui",
        "check_in": "2026-05-20",
        "check_out": "2026-05-23",
        "rooms_needed": 1,
        "requested_slots": 6,
        "request_ts": "2026-05-18T09:50:00Z",
    }


def _mono_full_soldout() -> dict:
    # 最新观测事件（09:40）：满房。先写入。
    return {
        "offer_id": "OFR-MONO-1",
        "hotel_id": "HTL-MONO-1",
        "hotel_name": "单调房态验收酒店",
        "chain_group": "MonoGroup",
        "district": "lujiazui",
        "room_type": "business_king",
        "tier": "comfort",
        "nightly_rate": 620.0,
        "available_rooms": 0,
        "valid_from": "2026-05-19",
        "valid_until": "2026-05-25",
        "observed_at": "2026-05-18T09:40:00Z",
        "quote_ttl_sec": 7200,
        "distance_km": 0.9,
        "commission_rate": 0.12,
        "base_relevance": 0.84,
    }


def _mono_late_old_with_backfill() -> dict:
    # 晚到旧包：观测事件更旧（09:05）却更晚写入；声称仍有 5 间房，
    # 并携带补录价格 566。
    return {
        "offer_id": "OFR-MONO-1",
        "hotel_id": "HTL-MONO-1",
        "hotel_name": "单调房态验收酒店",
        "chain_group": "MonoGroup",
        "district": "lujiazui",
        "room_type": "business_king",
        "tier": "comfort",
        "nightly_rate": 588.0,
        "available_rooms": 5,
        "valid_from": "2026-05-19",
        "valid_until": "2026-05-25",
        "observed_at": "2026-05-18T09:05:00Z",
        "quote_ttl_sec": 7200,
        "distance_km": 0.9,
        "commission_rate": 0.12,
        "base_relevance": 0.84,
        "price_backfill": True,
        "backfill_price": 566.0,
    }


class TestEventTimeMonotonicRateIngestion(unittest.TestCase):
    def test_ledger_arbitrates_by_event_time_and_captures_backfill_price(self) -> None:
        ledger = StayLedger(":memory:")
        try:
            bootstrap_ledger(ledger, policy_path=default_policy_path())

            first = ledger.ingest_rate_snapshots([_mono_full_soldout()])
            self.assertEqual(first.rate_revision, 1)
            self.assertEqual(len(first.late_state_suppressed), 0)

            second = ledger.ingest_rate_snapshots([_mono_late_old_with_backfill()])
            self.assertEqual(second.rate_revision, 2)
            self.assertEqual(len(second.late_state_suppressed), 1)
            decision = second.late_state_suppressed[0]
            self.assertEqual(decision.offer_id, "OFR-MONO-1")
            self.assertEqual(decision.action, "late_state_suppressed")
            self.assertEqual(decision.late_observed_at, "2026-05-18T09:05:00Z")
            self.assertEqual(decision.effective_observed_at, "2026-05-18T09:40:00Z")
            self.assertEqual(len(second.price_backfills), 1)
            self.assertAlmostEqual(second.price_backfills[0].backfilled_rate, 566.0)

            rev, rows = ledger.list_latest_rate_snapshots()
            self.assertEqual(rev, 2)
            effective = next(r for r in rows if r.offer_id == "OFR-MONO-1")
            # 最新满房状态必须保留，晚到旧包不得复活可售房量。
            self.assertEqual(effective.available_rooms, 0)
            # 补录价格作为价格补充合并到有效快照。
            self.assertAlmostEqual(effective.nightly_rate, 566.0)

            out = execute_ranking_pipeline(
                ledger=ledger,
                request_payload=_mono_request(),
                persist_receipt=False,
            )
            slate_ids = [row["offer_id"] for row in out["ranked_slate"]]
            self.assertNotIn("OFR-MONO-1", slate_ids)

            drop = next(d for d in out["freshness"]["dropped"] if d["offer_id"] == "OFR-MONO-1")
            self.assertEqual(drop["drop_reason"], "insufficient_room_inventory")
            self.assertEqual(drop["available_rooms"], 0)

            event_actions = {
                (e["offer_id"], e["action"]) for e in out["freshness"]["monotonic_events"]
            }
            self.assertIn(("OFR-MONO-1", "late_state_suppressed"), event_actions)
            self.assertTrue(
                any(
                    b["offer_id"] == "OFR-MONO-1" and abs(b["backfilled_rate"] - 566.0) < 1e-9
                    for b in out["freshness"]["price_backfills"]
                )
            )
            finding_codes = {f["code"] for f in out["reconciliation"]["findings"]}
            self.assertIn("LATE_RATE_STATE_MONOTONIC", finding_codes)
            self.assertIn("PRICE_BACKFILL_CAPTURED", finding_codes)
            self.assertTrue(out["reconciliation"]["passed_all_checks"])
        finally:
            ledger.close()

    def test_http_rates_update_sequence_and_rank_entry_hold_monotonicity(self) -> None:
        ledger = StayLedger(":memory:")
        try:
            bootstrap_ledger(ledger, policy_path=default_policy_path())

            st1, resp1 = dispatch_request(
                "POST", "/api/rates/update", {"rate_updates": [_mono_full_soldout()]}, ledger
            )
            self.assertEqual(st1, 200)
            self.assertEqual(resp1["rate_revision"], 1)
            self.assertEqual(resp1["monotonic"]["late_state_suppressed"], [])

            st2, resp2 = dispatch_request(
                "POST", "/api/rates/update", {"rate_updates": [_mono_late_old_with_backfill()]}, ledger
            )
            self.assertEqual(st2, 200)
            self.assertEqual(resp2["rate_revision"], 2)
            self.assertEqual(len(resp2["monotonic"]["late_state_suppressed"]), 1)
            self.assertAlmostEqual(
                resp2["monotonic"]["price_backfills"][0]["backfilled_rate"], 566.0
            )

            st_rank, rank_resp = dispatch_request(
                "POST",
                "/api/rank",
                {"request": _mono_request(), "persist_receipt": False},
                ledger,
            )
            self.assertEqual(st_rank, 200)
            slate_ids = {row["offer_id"] for row in rank_resp["ranked_slate"]}
            self.assertNotIn("OFR-MONO-1", slate_ids)
            self.assertTrue(rank_resp["reconciliation"]["passed_all_checks"])
        finally:
            ledger.close()


class TestRoomTypeGranularIPS(unittest.TestCase):
    def test_room_type_ips_separates_sibling_room_types_with_hierarchical_shrink(self) -> None:
        history = [
            BookingRecord("B1", "E1", "HTL-RT", "business_king", "2026-05-01T10:00:00Z", 1, 1, 8, 540.0),
            BookingRecord("B2", "E2", "HTL-RT", "business_king", "2026-05-02T10:00:00Z", 1, 1, 7, 542.0),
            BookingRecord("B3", "E3", "HTL-RT", "business_king", "2026-05-03T10:00:00Z", 1, 1, 3, 538.0),
            BookingRecord("B4", "E4", "HTL-RT", "business_king", "2026-05-04T10:00:00Z", 1, 0, 1, 590.0),
            BookingRecord("B5", "E5", "HTL-RT", "standard_queen", "2026-05-05T10:00:00Z", 1, 0, 1, 460.0),
            BookingRecord("B6", "E6", "HTL-RT", "standard_queen", "2026-05-06T10:00:00Z", 1, 0, 2, 455.0),
        ]
        room_rates = BookingScorerService.estimate_ips_room_type_rates(history, prior_rate=0.30)
        king = room_rates["HTL-RT::business_king"]
        queen = room_rates["HTL-RT::standard_queen"]
        self.assertGreater(king, queen)
        self.assertGreater(king, 0.8)
        self.assertLess(queen, king)

        # 酒店级粗粒度接口保持向后兼容（既有 TRAP-50 测试依赖其字符串键）。
        hotel_rates = BookingScorerService.estimate_ips_rates(history, prior_rate=0.30)
        self.assertIn("HTL-RT", hotel_rates)

    def test_acceptance_scenario_pipeline_uses_room_type_rates_in_slate(self) -> None:
        payload = load_json_file(default_sample_path("late_arrival_coldstart.json"))
        ledger = StayLedger(":memory:")
        try:
            bootstrap_ledger(ledger, policy_path=default_policy_path())
            out = execute_ranking_pipeline(
                ledger=ledger,
                request_payload=payload["request"],
                inline_offers=payload["offers"],
                inline_bookings=payload["booking_history"],
                persist_receipt=False,
            )
            signals = out["ranking_signals"]
            king = signals["ips_room_type_rates"]["HTL-TASK-201::business_king"]
            queen = signals["ips_room_type_rates"]["HTL-TASK-201::standard_queen"]
            self.assertGreater(king, queen)

            by_id = {row["offer_id"]: row for row in out["ranked_slate"]}
            self.assertIn("OFR-TASK-002", by_id)
            self.assertAlmostEqual(
                by_id["OFR-TASK-002"]["room_type_ips_conv"], king, places=5
            )
            self.assertEqual(by_id["OFR-TASK-002"]["conversion_granularity"], "room_type")

            # 乱序满房对在排序入口仍被剔除，补录价格留痕。
            self.assertNotIn("OFR-TASK-001", by_id)
            self.assertTrue(
                any(e["action"] == "late_state_suppressed" for e in out["freshness"]["monotonic_events"])
            )
            self.assertTrue(
                any(b["backfilled_rate"] == 566.0 for b in out["freshness"]["price_backfills"])
            )
        finally:
            ledger.close()


class TestNewAgreementColdStartExploration(unittest.TestCase):
    @staticmethod
    def _scarce_request() -> dict:
        return {
            "request_id": "REQ-COLD-RESCUE",
            "traveler_id": "EMP-COLD-1",
            "employee_grade": "P6",
            "city_code": "SHA",
            "city_tier": "tier1",
            "target_district": "lujiazui",
            "check_in": "2026-05-20",
            "check_out": "2026-05-23",
            "rooms_needed": 1,
            "requested_slots": 3,
            "request_ts": "2026-05-18T09:30:00Z",
        }

    @staticmethod
    def _scarce_bookings() -> list[dict]:
        return [
            {"booking_id": "B1", "traveler_id": "E1", "hotel_id": "HTL-OLD-1", "room_type": "business_king", "booked_at": "2026-05-02T10:00:00Z", "stayed_nights": 1, "converted": 1, "impression_rank": 7, "nightly_rate": 520.0},
            {"booking_id": "B2", "traveler_id": "E2", "hotel_id": "HTL-OLD-1", "room_type": "business_king", "booked_at": "2026-05-04T10:00:00Z", "stayed_nights": 1, "converted": 1, "impression_rank": 6, "nightly_rate": 522.0},
            {"booking_id": "B3", "traveler_id": "E3", "hotel_id": "HTL-OLD-2", "room_type": "business_king", "booked_at": "2026-05-05T10:00:00Z", "stayed_nights": 1, "converted": 1, "impression_rank": 5, "nightly_rate": 540.0},
            {"booking_id": "B4", "traveler_id": "E4", "hotel_id": "HTL-OLD-2", "room_type": "business_king", "booked_at": "2026-05-06T10:00:00Z", "stayed_nights": 1, "converted": 1, "impression_rank": 4, "nightly_rate": 545.0},
            {"booking_id": "B5", "traveler_id": "E5", "hotel_id": "HTL-OLD-3", "room_type": "business_king", "booked_at": "2026-05-07T10:00:00Z", "stayed_nights": 1, "converted": 1, "impression_rank": 3, "nightly_rate": 560.0},
            {"booking_id": "B6", "traveler_id": "E6", "hotel_id": "HTL-OLD-3", "room_type": "business_king", "booked_at": "2026-05-08T10:00:00Z", "stayed_nights": 1, "converted": 0, "impression_rank": 1, "nightly_rate": 565.0},
        ]

    def _scarce_offers(self, cold_marker: bool) -> list[dict]:
        def make(oid, hid, rate, base, distance, chain, cold=False):
            item = {
                "offer_id": oid, "hotel_id": hid, "hotel_name": f"Hotel {hid}",
                "chain_group": chain, "district": "lujiazui", "room_type": "business_king",
                "tier": "comfort", "nightly_rate": rate, "available_rooms": 5,
                "valid_from": "2026-05-20", "valid_until": "2026-05-24",
                "observed_at": "2026-05-18T09:28:00Z", "quote_ttl_sec": 900,
                "distance_km": distance, "commission_rate": 0.12, "base_relevance": base,
            }
            if cold:
                item["new_agreement"] = True
                item["agreement_signed_at"] = "2026-05-02T10:00:00Z"
            return item

        return [
            make("O-OLD-1", "HTL-OLD-1", 520.0, 0.86, 0.7, "ChainA"),
            make("O-OLD-2", "HTL-OLD-2", 540.0, 0.84, 1.0, "ChainB"),
            make("O-OLD-3", "HTL-OLD-3", 560.0, 0.82, 1.4, "ChainC"),
            make("O-COLD", "HTL-NEW", 600.0, 0.72, 4.0, "ChainNew", cold=cold_marker),
        ]

    def _run_scarce(self, cold_marker: bool) -> dict:
        ledger = StayLedger(":memory:")
        try:
            ledger.publish_policy_version(
                version_id="pol-cold-rescue",
                policy_label="comfort-only cold rescue",
                grade_caps_cny={"tier1": {"P6": 620.0}},
                tier_slot_weights={"comfort": 10.0},
                rules=[
                    {
                        "rule_id": "R-CAP", "rule_type": "grade_cap", "scope_type": "all",
                        "scope_value": "*", "action": "CAP_CHECK", "priority": 60,
                        "cap_override": None, "reason": "cap",
                    }
                ],
                activate=True,
            )
            return execute_ranking_pipeline(
                ledger=ledger,
                request_payload=self._scarce_request(),
                inline_offers=self._scarce_offers(cold_marker),
                inline_bookings=self._scarce_bookings(),
                persist_receipt=False,
                cold_start_hotel_ids=[],
            )
        finally:
            ledger.close()

    def test_exploration_rescues_zero_order_new_agreement_in_scarce_slate(self) -> None:
        off = self._run_scarce(cold_marker=False)
        on = self._run_scarce(cold_marker=True)

        off_ids = [row["offer_id"] for row in off["ranked_slate"]]
        on_ids = [row["offer_id"] for row in on["ranked_slate"]]
        # 无探索时：四个 comfort 候选抢 3 坑，全压平先验的新店垫底被挤出。
        self.assertEqual(off_ids, ["O-OLD-1", "O-OLD-2", "O-OLD-3"])
        self.assertNotIn("O-COLD", off_ids)
        # 有冷启探索时：新店被救入第 3 坑。
        self.assertEqual(on_ids, ["O-OLD-1", "O-OLD-2", "O-COLD"])

        cold_row = next(row for row in on["ranked_slate"] if row["offer_id"] == "O-COLD")
        self.assertTrue(cold_row["cold_start_exploration"])
        self.assertGreater(cold_row["exploration_bonus"], 0.0)
        self.assertTrue(cold_row["boost_applied"])
        self.assertEqual(on["ranking_signals"]["cold_start_hotel_ids"], ["HTL-NEW"])
        finding_codes = {f["code"] for f in on["reconciliation"]["findings"]}
        self.assertIn("COLD_START_EXPLORATION", finding_codes)
        self.assertTrue(on["reconciliation"]["passed_all_checks"])

    def test_sample_scenario_flags_only_the_new_agreement_hotel(self) -> None:
        payload = load_json_file(default_sample_path("late_arrival_coldstart.json"))
        ledger = StayLedger(":memory:")
        try:
            bootstrap_ledger(ledger, policy_path=default_policy_path())
            out = execute_ranking_pipeline(
                ledger=ledger,
                request_payload=payload["request"],
                inline_offers=payload["offers"],
                inline_bookings=payload["booking_history"],
                persist_receipt=False,
            )
            by_hotel = {row["hotel_id"]: row for row in out["ranked_slate"]}
            self.assertTrue(by_hotel["HTL-TASK-301"]["cold_start_exploration"])
            # HTL-TASK-401 同样零单但无新签协议信号，不得享受冷启探索。
            self.assertFalse(by_hotel["HTL-TASK-401"]["cold_start_exploration"])
            self.assertEqual(out["ranking_signals"]["cold_start_offer_ids"], ["OFR-TASK-004"])
        finally:
            ledger.close()

    def test_policy_new_agreement_rule_without_offer_marker_triggers_exploration(self) -> None:
        ledger = StayLedger(":memory:")
        try:
            ledger.publish_policy_version(
                version_id="pol-new-agreement",
                policy_label="新签协议策略",
                grade_caps_cny={"tier1": {"P6": 620.0}},
                tier_slot_weights={"comfort": 10.0},
                rules=[
                    {
                        "rule_id": "R-CAP", "rule_type": "grade_cap", "scope_type": "all",
                        "scope_value": "*", "action": "CAP_CHECK", "priority": 60,
                        "cap_override": None, "reason": "差标",
                    },
                    {
                        "rule_id": "R-CTR-NEW", "rule_type": "contract_whitelist",
                        "scope_type": "hotel_id", "scope_value": "HTL-POL-NEW",
                        "action": "ALLOW_OVERRIDE", "priority": 80,
                        "cap_override": 700.0,
                        "reason": "2026年5月新签协议酒店，冷启扶持",
                        "newly_signed": True,
                        "signed_at": "2026-05-02T10:00:00Z",
                    },
                ],
                activate=True,
            )
            offers = [
                {
                    "offer_id": "O-POL-OLD", "hotel_id": "HTL-POL-OLD", "hotel_name": "存量协议店",
                    "chain_group": "ChainOld", "district": "lujiazui", "room_type": "business_king",
                    "tier": "comfort", "nightly_rate": 520.0, "available_rooms": 5,
                    "valid_from": "2026-05-20", "valid_until": "2026-05-24",
                    "observed_at": "2026-05-18T09:28:00Z", "quote_ttl_sec": 900,
                    "distance_km": 0.8, "commission_rate": 0.12, "base_relevance": 0.85,
                },
                {
                    "offer_id": "O-POL-NEW", "hotel_id": "HTL-POL-NEW", "hotel_name": "策略新签店",
                    "chain_group": "ChainNewPolicy", "district": "lujiazui", "room_type": "business_king",
                    "tier": "comfort", "nightly_rate": 640.0, "available_rooms": 4,
                    "valid_from": "2026-05-20", "valid_until": "2026-05-24",
                    "observed_at": "2026-05-18T09:29:00Z", "quote_ttl_sec": 900,
                    "distance_km": 0.7, "commission_rate": 0.10, "base_relevance": 0.84,
                },
            ]
            bookings = [
                {"booking_id": "BP1", "traveler_id": "EP1", "hotel_id": "HTL-POL-OLD", "room_type": "business_king", "booked_at": "2026-05-09T10:00:00Z", "stayed_nights": 1, "converted": 1, "impression_rank": 2, "nightly_rate": 520.0},
            ]
            out = execute_ranking_pipeline(
                ledger=ledger,
                request_payload=self._scarce_request(),
                inline_offers=offers,
                inline_bookings=bookings,
                persist_receipt=False,
            )
            self.assertIn("HTL-POL-NEW", out["ranking_signals"]["cold_start_hotel_ids"])
            new_row = next(r for r in out["ranked_slate"] if r["hotel_id"] == "HTL-POL-NEW")
            self.assertTrue(new_row["cold_start_exploration"])
            # 协议白名单仍是裁决赢家，冷启 BOOST 不覆盖治理结论。
            self.assertEqual(new_row["winning_rule_id"], "R-CTR-NEW")
            self.assertEqual(new_row["policy_verdict"], "ALLOW_CONTRACT_OVERRIDE")
        finally:
            ledger.close()

    def test_cli_rank_entry_acceptance_scenario(self) -> None:
        scenario_path = default_sample_path("late_arrival_coldstart.json")
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = cli_main(["rank", "--input", str(scenario_path)])
        self.assertEqual(code, 0)
        out = json.loads(buffer.getvalue())
        slate_ids = {row["offer_id"] for row in out["ranked_slate"]}
        self.assertNotIn("OFR-TASK-001", slate_ids)
        self.assertIn("OFR-TASK-004", slate_ids)
        cold = next(row for row in out["ranked_slate"] if row["offer_id"] == "OFR-TASK-004")
        self.assertTrue(cold["cold_start_exploration"])
        self.assertTrue(out["reconciliation"]["passed_all_checks"])


if __name__ == "__main__":
    unittest.main()
