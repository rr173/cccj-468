"""Tests for loss registration, found-report matching and forced claims."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from weight_lab.api import create_server
from weight_lab.loss import analyze_report_matching
from weight_lab.service import LabService, ServiceError


CAMPUSES = [("CA", "甲校区总库"), ("CB", "乙校区使用楼"),
            ("CC", "丙校区拾获库"), ("CD", "丁校区拾获库")]


class LossTestBase:
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "loss.db"
        self.s = LabService(str(self.db_path))
        self._seed_org()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _seed_org(self) -> None:
        s = self.s
        s.create_class("CLASS-L", "遗失追踪班")
        s.create_project("CLASS-L", "宽量程课题", "0", "10000",
                         project_id="P-L", code="P-L")
        for aid in ("WA", "WB", "WC", "WD"):
            s.register_asset(aid, label=f"教学砝码 {aid}", nominal_mass_g="100")
            s.register_measurement({
                "measurement_no": f"M-{aid}", "kind": "individual",
                "asset_id": aid, "lower_g": "100", "upper_g": "100",
            })
        for cid, name in CAMPUSES:
            s.create_campus(cid, name)
        s.create_combination("CLASS-L", "P-L", ["WA", "WB", "WC"],
                             combination_id="SET-L", code="SET-L")
        s.create_combination("CLASS-L", "P-L", ["WC"],
                             combination_id="SET-WC", code="SET-WC")
        s.create_combination("CLASS-L", "P-L", ["WA"],
                             combination_id="SET-WA", code="SET-WA")

    def run_loan_to_pickup(self, *, rid="RES-L", combo="SET-L", use_campus="CB",
                           start=30, end=60, assets=("WA", "WB", "WC"),
                           reg_campus="CA", bus="BUS-L", dep=10, arr=20):
        s = self.s
        s.register_circulation({"campus_id": reg_campus, "asset_ids": list(assets)})
        s.create_shuttle({
            "shuttle_id": bus, "origin_campus_id": reg_campus,
            "destination_campus_id": use_campus,
            "depart_minute": dep, "arrive_minute": arr, "capacity": 4,
        })
        s.create_reservation({
            "reservation_id": rid, "combination_id": combo, "campus_id": use_campus,
            "start_minute": start, "end_minute": end,
        })
        s.advance_clock({"to_minute": dep})
        s.confirm_shuttle_loading(bus)
        s.advance_clock({"to_minute": arr})
        s.sign_shuttle_receipt(bus)
        s.advance_clock({"to_minute": start})
        s.pickup_reservation(rid)
        return start, end

    def register_standard_loss(self, **kw):
        self.s.advance_clock({"to_minute": kw.pop("minute", 60)})
        payload = {
            "loss_case_id": "LOSS-1", "reservation_id": "RES-L",
            "returned_asset_ids": ["WC"], "lost_asset_ids": ["WA", "WB"],
        }
        payload.update(kw)
        return self.s.register_loss_case(payload)

    def expect_error(self, fn, code: str, status: int | None = None):
        with self.assertRaises(ServiceError) as ctx:
            fn()
        self.assertEqual(ctx.exception.code, code, ctx.exception)
        if status is not None:
            self.assertEqual(ctx.exception.status, status)
        return ctx.exception


class MatchingEngineTests(unittest.TestCase):
    def test_canonical_two_campus_example_is_forced(self):
        # 甲校报告可能 A/B，乙校报告只可能 A -> 甲=B, 乙=A
        analysis = analyze_report_matching([
            ("RPT-JIA", [1, 2]),
            ("RPT-YI", [1]),
        ])
        self.assertEqual(analysis["max_matching_size"], 2)
        self.assertEqual(analysis["forced_by_report"],
                         {"RPT-JIA": 2, "RPT-YI": 1})

    def test_single_ambiguous_report_has_no_forced_claim(self):
        analysis = analyze_report_matching([("RPT-ONLY", [1, 2])])
        self.assertEqual(analysis["max_matching_size"], 1)
        self.assertEqual(analysis["forced_by_report"], {})

    def test_shared_candidate_leaves_duplicate_reports_unforced(self):
        # Three reports, two only-candidate-A reports compete; only the
        # report uniquely tied to B is determinable.
        analysis = analyze_report_matching([
            ("R1", [1]), ("R2", [1]), ("R3", [2]),
        ])
        self.assertEqual(analysis["max_matching_size"], 2)
        self.assertEqual(analysis["forced_by_report"], {"R3": 2})


class LossRegistrationTests(LossTestBase, unittest.TestCase):
    def test_loss_registration_partition_rules_and_ledger(self):
        self.run_loan_to_pickup()
        # Before the planned end minute the registration is rejected.
        self.expect_error(
            lambda: self.s.register_loss_case({
                "reservation_id": "RES-L",
                "returned_asset_ids": ["WC"], "lost_asset_ids": ["WA", "WB"],
            }),
            "loss-before-end", 409,
        )
        self.s.advance_clock({"to_minute": 60})

        # Lost group must be non-empty.
        self.expect_error(
            lambda: self.s.register_loss_case({
                "reservation_id": "RES-L",
                "returned_asset_ids": ["WA", "WB", "WC"], "lost_asset_ids": [],
            }),
            "loss-group-empty", 400,
        )
        # Missing one pickup entity.
        self.expect_error(
            lambda: self.s.register_loss_case({
                "reservation_id": "RES-L",
                "returned_asset_ids": ["WC"], "lost_asset_ids": ["WA"],
            }),
            "loss-partition-mismatch", 400,
        )
        # Overlap between groups.
        self.expect_error(
            lambda: self.s.register_loss_case({
                "reservation_id": "RES-L",
                "returned_asset_ids": ["WC", "WA"], "lost_asset_ids": ["WA", "WB"],
            }),
            "loss-partition-mismatch", 400,
        )
        # Entity not on the original pickup manifest.
        self.expect_error(
            lambda: self.s.register_loss_case({
                "reservation_id": "RES-L",
                "returned_asset_ids": ["WC", "WD"], "lost_asset_ids": ["WA", "WB"],
            }),
            "loss-partition-mismatch", 400,
        )

        case = self.register_standard_loss()
        self.assertEqual(case["id"], "LOSS-1")
        self.assertEqual(case["status"], "open")
        self.assertEqual(case["class_id"], "CLASS-L")
        self.assertEqual(case["campus_id"], "CB")
        self.assertEqual(case["returned_asset_ids"], ["WC"])
        self.assertEqual(case["lost_asset_ids"], ["WA", "WB"])
        self.assertEqual(case["open_item_count"], 2)

        # Returned entity is back at the use campus with a returned ledger event.
        wc = self.s.asset_location("WC")
        self.assertEqual(wc["location"]["kind"], "at_campus")
        self.assertEqual(wc["location"]["campus_id"], "CB")
        self.assertEqual(wc["timeline"][-1]["kind"], "returned")
        self.assertEqual(wc["timeline"][-1]["detail"]["loss_case_id"], "LOSS-1")

        # Lost entities are visibly lost at the last known campus and blocked.
        for aid in ("WA", "WB"):
            view = self.s.asset_location(aid)
            self.assertEqual(view["location"]["kind"], "lost", aid)
            self.assertEqual(view["location"]["campus_id"], "CB", aid)
            self.assertEqual(view["location"]["status_hint"], "declared-lost-unresolved")
            self.assertEqual(view["timeline"][-1]["kind"], "lost")

        # One loss case per reservation; ordinary whole-group return is closed.
        self.expect_error(
            lambda: self.register_standard_loss(), "loss-case-exists", 409
        )
        self.expect_error(
            lambda: self.s.return_reservation("RES-L"),
            "reservation-in-loss-processing", 409,
        )

        # Original pickup record remains fully queryable.
        res = self.s.get_reservation("RES-L")
        self.assertEqual(res["pickup"]["asset_ids"], ["WA", "WB", "WC"])
        self.assertEqual(res["status"], "picked_up")
        self.assertIsNotNone(res["loss_case"])
        self.assertEqual(res["loss_case"]["id"], "LOSS-1")
        self.assertEqual(res["loss_case"]["open_item_count"], 2)

        # Open loss items carry the original reservation and class.
        items = self.s.list_loss_items(status="open")
        self.assertEqual({i["asset_id"] for i in items}, {"WA", "WB"})
        self.assertTrue(all(i["reservation_id"] == "RES-L"
                            and i["class_id"] == "CLASS-L" for i in items))

    def test_returned_entity_continues_turnover_and_lost_blocks_orders(self):
        self.run_loan_to_pickup()
        self.register_standard_loss()

        # The actually returned WC immediately serves a new same-campus order.
        reuse = self.s.create_reservation({
            "reservation_id": "RES-REUSE", "combination_id": "SET-WC",
            "campus_id": "CB", "start_minute": 70, "end_minute": 90,
        })
        self.assertEqual(reuse["status"], "confirmed")
        self.assertEqual(reuse["routes"], {})  # already at the target campus
        self.s.advance_clock({"to_minute": 70})
        self.assertEqual(self.s.pickup_reservation("RES-REUSE")["status"], "picked_up")
        self.s.advance_clock({"to_minute": 90})
        done = self.s.return_reservation("RES-REUSE")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(self.s.asset_location("WC")["location"]["campus_id"], "CB")

        # A new order whose combination contains a lost entity cannot be kept.
        blocked = self.s.create_reservation({
            "reservation_id": "RES-BLOCK", "combination_id": "SET-L",
            "campus_id": "CB", "start_minute": 100, "end_minute": 120,
        })
        self.assertEqual(blocked["status"], "waiting")
        self.assertEqual(blocked["wait_reason"], "asset-blocked")
        self.assertIn("WA", blocked["decision"]["blocked_assets"])
        self.assertIn("WB", blocked["decision"]["blocked_assets"])
        self.expect_error(
            lambda: self.s.pickup_reservation("RES-BLOCK"),
            "reservation-not-confirmed", 409,
        )

    def test_back_to_back_order_sharing_lost_assets_is_demoted(self):
        # RES-B2 is a pre-confirmed back-to-back order on the same combo.
        self.s.register_circulation({"campus_id": "CA",
                                     "asset_ids": ["WA", "WB", "WC"]})
        self.s.create_shuttle({
            "shuttle_id": "BUS-L", "origin_campus_id": "CA",
            "destination_campus_id": "CB", "depart_minute": 10,
            "arrive_minute": 20, "capacity": 4,
        })
        self.s.create_reservation({
            "reservation_id": "RES-L", "combination_id": "SET-L", "campus_id": "CB",
            "start_minute": 30, "end_minute": 60,
        })
        back = self.s.create_reservation({
            "reservation_id": "RES-B2", "combination_id": "SET-L", "campus_id": "CB",
            "start_minute": 60, "end_minute": 90,
        })
        self.assertEqual(back["status"], "confirmed")

        self.s.advance_clock({"to_minute": 10})
        self.s.confirm_shuttle_loading("BUS-L")
        self.s.advance_clock({"to_minute": 20})
        self.s.sign_shuttle_receipt("BUS-L")
        self.s.advance_clock({"to_minute": 30})
        self.s.pickup_reservation("RES-L")
        self.register_standard_loss()

        # The loss transaction's replan demotes the back-to-back order because
        # WA/WB are unresolved; its plan legs are withdrawn.
        after = self.s.get_reservation("RES-B2")
        self.assertEqual(after["status"], "waiting")
        self.assertEqual(after["wait_reason"], "asset-blocked")
        self.assertEqual(after["plan_legs"], [])
        self.expect_error(
            lambda: self.s.pickup_reservation("RES-B2"),
            "reservation-not-confirmed", 409,
        )


class FoundReportMatchingTests(LossTestBase, unittest.TestCase):
    def _two_open_losses(self):
        self.run_loan_to_pickup()
        self.register_standard_loss()
        items = {i["asset_id"]: i for i in self.s.list_loss_items(status="open")}
        return items["WA"]["id"], items["WB"]["id"]

    def test_joint_two_campus_clues_force_and_route_recovery(self):
        wa_id, wb_id = self._two_open_losses()

        # Only the ambiguous report: no claim is determinable.
        self.s.register_found_report({
            "report_id": "RPT-JIA", "campus_id": "CC",
            "note": "编号模糊，可能是 WA 或 WB",
            "candidates": [
                {"reservation_id": "RES-L", "asset_id": "WA"},
                {"reservation_id": "RES-L", "asset_id": "WB"},
            ],
        })
        matching = self.s.loss_matching()
        self.assertEqual(matching["max_matching_size"], 1)
        self.assertEqual(matching["forced_by_report"], {})
        self.expect_error(
            lambda: self.s.confirm_found_claim(
                "RPT-JIA", {"reservation_id": "RES-L", "asset_id": "WA"}),
            "claim-not-determinable", 409,
        )
        # Nothing changed ownership or location.
        wa = self.s.list_loss_items(asset_id="WA")[0]
        self.assertEqual(wa["status"], "open")
        self.assertEqual(self.s.asset_location("WA")["location"]["kind"], "lost")

        # Second campus report only points at WA: both assignments forced.
        self.s.register_found_report({
            "report_id": "RPT-YI", "campus_id": "CD",
            "candidates": [{"loss_item_id": wa_id}],
        })
        matching = self.s.loss_matching()
        self.assertEqual(matching["max_matching_size"], 2)
        self.assertEqual(matching["forced_by_report"],
                         {"RPT-JIA": wb_id, "RPT-YI": wa_id})
        claims = {(c["report_id"]): c for c in matching["forced_claims"]}
        self.assertEqual(claims["RPT-YI"]["asset_id"], "WA")
        self.assertEqual(claims["RPT-YI"]["report_campus_id"], "CD")
        self.assertEqual(claims["RPT-JIA"]["asset_id"], "WB")
        self.assertEqual(claims["RPT-JIA"]["report_campus_id"], "CC")
        self.assertTrue(all(r["confirmable"] for r in matching["reports"]))

        # Submitting the non-forced pairing is rejected and changes nothing.
        self.expect_error(
            lambda: self.s.confirm_found_claim(
                "RPT-JIA", {"reservation_id": "RES-L", "asset_id": "WA"}),
            "claim-not-determinable", 409,
        )

        # Confirm the CD report -> WA: WA returns to CD stock at current minute.
        self.s.advance_clock({"to_minute": 150})
        out = self.s.confirm_found_claim(
            "RPT-YI", {"reservation_id": "RES-L", "asset_id": "WA"})
        self.assertEqual(out["claim"]["loss_item_id"], wa_id)
        self.assertEqual(out["claim"]["recovered_campus_id"], "CD")
        self.assertEqual(out["claim"]["recovered_at_minute"], 150)
        self.assertFalse(out["claim"]["loss_case_closed"])

        wa_view = self.s.asset_location("WA")
        self.assertEqual(wa_view["location"]["kind"], "at_campus")
        self.assertEqual(wa_view["location"]["campus_id"], "CD")
        self.assertEqual(wa_view["location"]["status_hint"],
                         "recovered-to-circulation")
        recovered_events = [e for e in wa_view["timeline"] if e["kind"] == "recovered"]
        self.assertEqual(len(recovered_events), 1)
        self.assertEqual(recovered_events[0]["campus_id"], "CD")
        self.assertEqual(recovered_events[0]["detail"]["report_id"], "RPT-YI")

        # Duplicate confirmation cannot re-settle or re-enter stock.
        self.expect_error(
            lambda: self.s.confirm_found_claim(
                "RPT-YI", {"reservation_id": "RES-L", "asset_id": "WA"}),
            "report-already-claimed", 409,
        )
        self.assertEqual(
            len([e for e in self.s.asset_location("WA")["timeline"]
                 if e["kind"] == "recovered"]), 1,
        )

        # WA's settled candidate leaves the matching; RPT-JIA is now forced to WB.
        matching = self.s.loss_matching()
        self.assertEqual(matching["forced_by_report"], {"RPT-JIA": wb_id})

        out2 = self.s.confirm_found_claim(
            "RPT-JIA", {"loss_item_id": wb_id})
        self.assertEqual(out2["claim"]["recovered_campus_id"], "CC")
        self.assertTrue(out2["claim"]["loss_case_closed"])
        case = self.s.get_loss_case("LOSS-1")
        self.assertEqual(case["status"], "closed")
        self.assertEqual(case["closed_at_minute"], 150)

        recovered = {i["asset_id"]: i for i in self.s.list_loss_items(status="recovered")}
        self.assertEqual(recovered["WA"]["recovery"]["campus_id"], "CD")
        self.assertEqual(recovered["WA"]["recovery"]["report_id"], "RPT-YI")
        self.assertEqual(recovered["WB"]["recovery"]["campus_id"], "CC")
        self.assertEqual(recovered["WB"]["recovery"]["report_id"], "RPT-JIA")

        reports = {r["report_id"]: r for r in self.s.list_found_reports()}
        self.assertEqual(reports["RPT-YI"]["status"], "claimed")
        self.assertEqual(reports["RPT-JIA"]["status"], "claimed")
        self.assertIsNotNone(reports["RPT-YI"]["claim"])

    def test_withdrawal_changes_matching_and_claimed_report_cannot_withdraw(self):
        wa_id, wb_id = self._two_open_losses()
        self.s.register_found_report({
            "report_id": "RPT-JIA", "campus_id": "CC",
            "candidates": [{"loss_item_id": wa_id}, {"loss_item_id": wb_id}],
        })
        self.s.register_found_report({
            "report_id": "RPT-YI", "campus_id": "CD",
            "candidates": [{"loss_item_id": wa_id}],
        })
        self.assertEqual(
            self.s.loss_matching()["forced_by_report"],
            {"RPT-JIA": wb_id, "RPT-YI": wa_id},
        )

        # Confirm the uniquely determined CD report first; a claimed report is
        # still queryable but can no longer be withdrawn.
        self.s.confirm_found_claim("RPT-YI", {"loss_item_id": wa_id})
        self.expect_error(
            lambda: self.s.withdraw_found_report("RPT-YI"),
            "report-already-claimed", 409,
        )
        self.assertEqual(self.s.get_found_report("RPT-YI")["status"], "claimed")

        # WA's settled candidate drops out; JIA is now forced to WB, but the
        # keeper withdraws that report instead of confirming it.
        self.assertEqual(
            self.s.loss_matching()["forced_by_report"],
            {"RPT-JIA": wb_id},
        )
        withdrawn = self.s.withdraw_found_report("RPT-JIA", {"reason": "线索作废"})
        self.assertEqual(withdrawn["status"], "withdrawn")
        self.assertIsNotNone(withdrawn["withdrawn_at_minute"])
        # The withdrawn report stays queryable with its candidates.
        detail = self.s.get_found_report("RPT-JIA")
        self.assertEqual(detail["status"], "withdrawn")
        self.assertEqual(len(detail["candidates"]), 2)
        # Its edges no longer participate in matching or confirmation.
        self.assertEqual(self.s.loss_matching()["forced_by_report"], {})
        self.expect_error(
            lambda: self.s.confirm_found_claim("RPT-JIA", {"loss_item_id": wb_id}),
            "report-withdrawn", 409,
        )
        self.expect_error(
            lambda: self.s.withdraw_found_report("RPT-JIA"),
            "report-already-withdrawn", 409,
        )
        # The WB loss remains open and untouched.
        self.assertEqual(self.s.list_loss_items(asset_id="WB", status="open")[0]["id"],
                         wb_id)

    def test_candidate_must_reference_open_loss(self):
        wa_id, _ = self._two_open_losses()
        self.s.register_found_report({
            "report_id": "RPT-1", "campus_id": "CC",
            "candidates": [{"loss_item_id": wa_id}],
        })
        self.s.confirm_found_claim("RPT-1", {"loss_item_id": wa_id})
        # The old, now-recovered loss cannot back a new report.
        self.expect_error(
            lambda: self.s.register_found_report({
                "report_id": "RPT-2", "campus_id": "CD",
                "candidates": [{"loss_item_id": wa_id}],
            }),
            "candidate-loss-not-open", 409,
        )
        # Empty / missing candidates are rejected.
        self.expect_error(
            lambda: self.s.register_found_report(
                {"report_id": "RPT-3", "campus_id": "CC", "candidates": []}),
            "found-report-needs-candidates", 400,
        )
        self.expect_error(
            lambda: self.s.register_found_report(
                {"report_id": "RPT-4", "campus_id": "CC"}),
            "found-report-needs-candidates", 400,
        )

    def test_recovered_entity_relost_on_new_order_old_report_cannot_claim(self):
        # First cycle: RES-L loses only WA (WB/WC returned), RPT-OLD at CD
        # identifies WA and returns it to CD.
        self.run_loan_to_pickup()
        self.s.advance_clock({"to_minute": 60})
        self.s.register_loss_case({
            "loss_case_id": "LOSS-1", "reservation_id": "RES-L",
            "returned_asset_ids": ["WB", "WC"], "lost_asset_ids": ["WA"],
        })
        old_item_id = self.s.list_loss_items(asset_id="WA", status="open")[0]["id"]
        self.s.register_found_report({
            "report_id": "RPT-OLD", "campus_id": "CD",
            "candidates": [{"loss_item_id": old_item_id}],
        })
        self.s.confirm_found_claim("RPT-OLD", {"loss_item_id": old_item_id})
        self.assertEqual(self.s.asset_location("WA")["location"]["campus_id"], "CD")

        # WA travels from CD on a new shuttle and is lost again on RES-2.
        self.s.create_shuttle({
            "shuttle_id": "BUS-2", "origin_campus_id": "CD",
            "destination_campus_id": "CB", "depart_minute": 70,
            "arrive_minute": 80, "capacity": 1,
        })
        self.s.create_reservation({
            "reservation_id": "RES-2", "combination_id": "SET-WA", "campus_id": "CB",
            "start_minute": 90, "end_minute": 110,
        })
        self.s.advance_clock({"to_minute": 70})
        self.s.confirm_shuttle_loading("BUS-2")
        self.s.advance_clock({"to_minute": 80})
        self.s.sign_shuttle_receipt("BUS-2")
        self.s.advance_clock({"to_minute": 90})
        self.s.pickup_reservation("RES-2")
        self.s.advance_clock({"to_minute": 110})
        self.s.register_loss_case({
            "loss_case_id": "LOSS-2", "reservation_id": "RES-2",
            "returned_asset_ids": [], "lost_asset_ids": ["WA"],
        })
        new_items = self.s.list_loss_items(asset_id="WA", status="open")
        self.assertEqual(len(new_items), 1)
        new_item_id = new_items[0]["id"]
        self.assertNotEqual(new_item_id, old_item_id)

        # The old claimed report cannot be used against the new loss order.
        self.expect_error(
            lambda: self.s.confirm_found_claim(
                "RPT-OLD", {"reservation_id": "RES-2", "asset_id": "WA"}),
            "report-already-claimed", 409,
        )

        # A fresh report at CC jointly/solely identifies the new loss and
        # returns WA to CC.
        self.s.register_found_report({
            "report_id": "RPT-NEW", "campus_id": "CC",
            "candidates": [{"reservation_id": "RES-2", "asset_id": "WA"}],
        })
        out = self.s.confirm_found_claim("RPT-NEW", {"loss_item_id": new_item_id})
        self.assertEqual(out["claim"]["recovered_campus_id"], "CC")
        self.assertTrue(out["claim"]["loss_case_closed"])

        wa_items = self.s.list_loss_items(asset_id="WA")
        self.assertEqual(len(wa_items), 2)
        self.assertEqual({i["status"] for i in wa_items}, {"recovered"})
        self.assertEqual(self.s.asset_location("WA")["location"]["campus_id"], "CC")

    def test_concurrent_duplicate_claim_has_single_winner(self):
        self.run_loan_to_pickup()
        self.register_standard_loss()
        wa_id = self.s.list_loss_items(asset_id="WA", status="open")[0]["id"]
        self.s.register_found_report({
            "report_id": "RPT-RACE", "campus_id": "CC",
            "candidates": [{"loss_item_id": wa_id}],
        })
        barrier = threading.Barrier(5)

        def claim():
            barrier.wait()
            try:
                self.s.confirm_found_claim("RPT-RACE", {"loss_item_id": wa_id})
                return "ok"
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: claim(), range(5)))
        self.assertEqual(results.count("ok"), 1, results)
        self.assertTrue(
            all(code == "report-already-claimed" for code in results if code != "ok"),
            results,
        )
        report = self.s.get_found_report("RPT-RACE")
        self.assertEqual(report["status"], "claimed")
        self.assertEqual(
            len([e for e in self.s.asset_location("WA")["timeline"]
                 if e["kind"] == "recovered"]), 1,
        )
        self.assertEqual(self.s.list_loss_items(asset_id="WA")[0]["status"],
                         "recovered")

    def test_concurrent_duplicate_loss_registration_has_single_case(self):
        self.run_loan_to_pickup()
        self.s.advance_clock({"to_minute": 60})
        barrier = threading.Barrier(4)

        def register():
            barrier.wait()
            try:
                self.s.register_loss_case({
                    "loss_case_id": "LOSS-RACE", "reservation_id": "RES-L",
                    "returned_asset_ids": ["WC"], "lost_asset_ids": ["WA", "WB"],
                })
                return "ok"
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: register(), range(4)))
        self.assertEqual(results.count("ok"), 1, results)
        self.assertTrue(
            all(code == "loss-case-exists" for code in results if code != "ok"),
            results,
        )
        cases = self.s.list_loss_cases(reservation_id="RES-L")
        self.assertEqual(len(cases), 1)
        self.assertEqual(len(self.s.list_loss_items(status="open")), 2)

    def test_state_survives_restart_and_claim_continues(self):
        wa_id, wb_id = self._two_open_losses()
        self.s.register_found_report({
            "report_id": "RPT-JIA", "campus_id": "CC",
            "candidates": [{"loss_item_id": wa_id}, {"loss_item_id": wb_id}],
        })
        self.s.register_found_report({
            "report_id": "RPT-YI", "campus_id": "CD",
            "candidates": [{"loss_item_id": wa_id}],
        })

        restarted = LabService(str(self.db_path))
        self.assertEqual(restarted.get_clock()["minute"], 60)
        matching = restarted.loss_matching()
        self.assertEqual(matching["max_matching_size"], 2)
        self.assertEqual(matching["forced_by_report"],
                         {"RPT-JIA": wb_id, "RPT-YI": wa_id})
        case = restarted.get_loss_case("LOSS-1")
        self.assertEqual(case["status"], "open")
        self.assertEqual(case["open_item_count"], 2)

        out = restarted.confirm_found_claim("RPT-YI", {"loss_item_id": wa_id})
        self.assertEqual(out["claim"]["recovered_campus_id"], "CD")
        # A second restart sees the settled state and can finish the case.
        restarted2 = LabService(str(self.db_path))
        m2 = restarted2.loss_matching()
        self.assertEqual(m2["forced_by_report"], {"RPT-JIA": wb_id})
        out2 = restarted2.confirm_found_claim("RPT-JIA", {"loss_item_id": wb_id})
        self.assertTrue(out2["claim"]["loss_case_closed"])
        self.assertEqual(restarted2.get_loss_case("LOSS-1")["status"], "closed")


class LossHttpTests(LossTestBase, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.server = create_server(self.s, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        super().tearDown()

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_loss_workflow_and_error_shapes(self):
        self.run_loan_to_pickup()
        self.s.advance_clock({"to_minute": 60})

        status, case = self.request("POST", "/api/loss-cases", {
            "loss_case_id": "LOSS-HTTP", "reservation_id": "RES-L",
            "returned_asset_ids": ["WC"], "lost_asset_ids": ["WA", "WB"],
        })
        self.assertEqual(status, 201, case)
        self.assertEqual(case["status"], "open")

        status, listed = self.request("GET", "/api/loss-cases?status=open")
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in listed], ["LOSS-HTTP"])

        status, open_items = self.request("GET", "/api/loss-items?open=true")
        self.assertEqual(status, 200)
        self.assertEqual({i["asset_id"] for i in open_items}, {"WA", "WB"})

        status, r1 = self.request("POST", "/api/found-reports", {
            "report_id": "RPT-CC", "campus_id": "CC",
            "candidates": [
                {"reservation_id": "RES-L", "asset_id": "WA"},
                {"reservation_id": "RES-L", "asset_id": "WB"},
            ],
        })
        self.assertEqual(status, 201, r1)
        self.assertEqual(len(r1["candidates"]), 2)

        status, r2 = self.request("POST", "/api/found-reports", {
            "report_id": "RPT-CD", "campus_id": "CD",
            "candidates": [{"reservation_id": "RES-L", "asset_id": "WA"}],
        })
        self.assertEqual(status, 201, r2)

        status, matching = self.request("GET", "/api/loss/matching")
        self.assertEqual(status, 200)
        self.assertEqual(matching["max_matching_size"], 2)
        self.assertEqual(
            {(c["report_id"], c["asset_id"]) for c in matching["forced_claims"]},
            {("RPT-CC", "WB"), ("RPT-CD", "WA")},
        )

        # Ambiguous / wrong pairing via HTTP is a 409 with the unified shape.
        status, bad = self.request(
            "POST", "/api/found-reports/RPT-CC/confirm-claim",
            {"reservation_id": "RES-L", "asset_id": "WA"})
        self.assertEqual(status, 409)
        self.assertEqual(bad["error"]["code"], "claim-not-determinable")

        status, claimed = self.request(
            "POST", "/api/found-reports/RPT-CD/confirm-claim",
            {"reservation_id": "RES-L", "asset_id": "WA"})
        self.assertEqual(status, 200, claimed)
        self.assertEqual(claimed["claim"]["recovered_campus_id"], "CD")

        status, dup = self.request(
            "POST", "/api/found-reports/RPT-CD/confirm-claim",
            {"reservation_id": "RES-L", "asset_id": "WA"})
        self.assertEqual(status, 409)
        self.assertEqual(dup["error"]["code"], "report-already-claimed")

        status, claimed2 = self.request(
            "POST", "/api/found-reports/RPT-CC/claim",
            {"reservation_id": "RES-L", "asset_id": "WB"})
        self.assertEqual(status, 200, claimed2)
        self.assertTrue(claimed2["claim"]["loss_case_closed"])

        status, final_case = self.request("GET", "/api/loss-cases/LOSS-HTTP")
        self.assertEqual(status, 200)
        self.assertEqual(final_case["status"], "closed")

        status, reports = self.request("GET", "/api/found-reports?status=claimed")
        self.assertEqual(status, 200)
        self.assertEqual({r["report_id"] for r in reports}, {"RPT-CC", "RPT-CD"})

        status, recovered = self.request("GET", "/api/loss-items?status=recovered")
        self.assertEqual(status, 200)
        destinations = {i["asset_id"]: i["recovery"]["campus_id"] for i in recovered}
        self.assertEqual(destinations, {"WA": "CD", "WB": "CC"})

        # Withdrawing a claimed report is rejected; unknown resources 404.
        status, withdrawn = self.request(
            "POST", "/api/found-reports/RPT-CC/withdraw", {})
        self.assertEqual(status, 409)
        self.assertEqual(withdrawn["error"]["code"], "report-already-claimed")

        status, missing = self.request("GET", "/api/loss-cases/NO-SUCH")
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"]["code"], "not_found")

        status, overview = self.request("GET", "/api/loss/overview")
        self.assertEqual(status, 200)
        self.assertEqual(overview["counts"]["loss_cases_closed"], 1)
        self.assertEqual(overview["counts"]["found_reports_claimed"], 2)

        # Intuitive path aliases route to the same handlers.
        status, alias_cases = self.request("GET", "/api/loss/cases")
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in alias_cases], ["LOSS-HTTP"])
        status, alias_case = self.request("GET", "/api/loss/cases/LOSS-HTTP")
        self.assertEqual(status, 200)
        self.assertEqual(alias_case["status"], "closed")
        status, alias_recovered = self.request("GET", "/api/loss/items?status=recovered")
        self.assertEqual(status, 200)
        self.assertEqual(len(alias_recovered), 2)
        status, alias_reports = self.request("GET", "/api/loss-reports")
        self.assertEqual(status, 200)
        self.assertEqual(len(alias_reports), 2)

        # Root index advertises the new entry points.
        status, root = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("/api/loss/matching", root["endpoints"])


if __name__ == "__main__":
    unittest.main()
