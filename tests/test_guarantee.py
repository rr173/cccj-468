"""Tests for guarantee accounts and cross-campus guarantee commitments."""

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
from weight_lab.guarantee import solve_guarantee_allocation
from weight_lab.service import LabService, ServiceError


class GuaranteeServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "guarantee.db"
        self.s = LabService(str(self.db_path))
        self._seed_world()

    def tearDown(self) -> None:
        self.temp.cleanup()

    # ------------------------------------------------------------- helpers

    def _seed_world(self) -> None:
        self.s.create_class("CLASS-G", "担保示范校")
        self.s.create_project(
            "CLASS-G", "宽量程课题", "0", "10000",
            project_id="P-G", code="P-G",
        )
        for i in range(1, 6):
            aid = f"WG{i:02d}"
            self.s.register_asset(aid, label=f"100g 砝码 {aid}", nominal_mass_g="100")
            self.s.register_measurement({
                "measurement_no": f"M-{aid}", "kind": "individual",
                "asset_id": aid, "lower_g": "100", "upper_g": "100",
            })
        self.s.create_campus("CA", "甲校区总库")
        self.s.create_campus("CB", "乙校区使用校区")
        self.s.create_campus("CC", "丙校区拾获站")
        self.s.create_combination(
            "CLASS-G", "P-G", ["WG01", "WG02", "WG03"],
            combination_id="SET-G3", code="SET-G3",
        )
        self.s.create_combination(
            "CLASS-G", "P-G", ["WG04", "WG05"],
            combination_id="SET-G2", code="SET-G2",
        )
        self.s.create_combination(
            "CLASS-G", "P-G", ["WG01"], combination_id="SET-W1", code="SET-W1",
        )
        self.s.create_combination(
            "CLASS-G", "P-G", ["WG02"], combination_id="SET-W2", code="SET-W2",
        )
        self.s.register_circulation({
            "campus_id": "CA",
            "asset_ids": ["WG01", "WG02", "WG03", "WG04", "WG05"],
        })
        self.s.create_shuttle({
            "shuttle_id": "BUS-G", "origin_campus_id": "CA",
            "destination_campus_id": "CB", "depart_minute": 10,
            "arrive_minute": 30, "capacity": 5,
        })

    def account(self, account_id: str = "GA", quota: int = 10, name: str | None = None):
        return self.s.create_guarantee_account({
            "account_id": account_id, "name": name or account_id, "quota": quota,
        })

    def guarantee_reservation(
        self,
        rid: str,
        combo: str = "SET-G3",
        *,
        start: int = 40,
        end: int = 80,
        campus: str = "CB",
        guarantees: list[dict] | None = None,
        account: str = "GA",
    ):
        if guarantees is None:
            guarantees = [
                {"asset_id": "WG01", "amount": 3, "account_ids": [account]},
                {"asset_id": "WG02", "amount": 4, "account_ids": [account]},
                {"asset_id": "WG03", "amount": 5, "account_ids": [account]},
            ]
        return self.s.create_reservation({
            "reservation_id": rid, "combination_id": combo, "campus_id": campus,
            "start_minute": start, "end_minute": end, "guarantees": guarantees,
        })

    def deliver_bus(self, bus_id: str = "BUS-G", load_at: int = 10, sign_at: int = 30):
        self.s.advance_clock({"to_minute": load_at})
        self.s.confirm_shuttle_loading(bus_id)
        self.s.advance_clock({"to_minute": sign_at})
        self.s.sign_shuttle_receipt(bus_id)

    def pickup(self, rid: str, minute: int):
        self.s.advance_clock({"to_minute": minute})
        return self.s.pickup_reservation(rid)

    def expect_error(self, fn, code: str, status: int | None = None):
        with self.assertRaises(ServiceError) as ctx:
            fn()
        self.assertEqual(ctx.exception.code, code, ctx.exception)
        if status is not None:
            self.assertEqual(ctx.exception.status, status)
        return ctx.exception

    # ------------------------------------------------------------- accounts

    def test_account_create_list_get_and_validation(self):
        created = self.s.create_guarantee_account({"name": "自动编号账户", "quota": 0})
        self.assertTrue(created["account_id"].startswith("GA-"))
        self.assertEqual(created["quota"], 0)
        self.assertEqual(created["locked_used"], 0)
        self.assertEqual(created["committed_used"], 0)
        self.assertEqual(created["available_quota"], 0)

        acc = self.account("GA-SCHOOL", quota=7, name="甲校担保额度")
        self.assertEqual(acc["account_id"], "GA-SCHOOL")
        self.assertEqual(acc["name"], "甲校担保额度")
        self.assertEqual(acc["quota"], 7)
        self.assertEqual(len(self.s.list_guarantee_accounts()), 2)
        detail = self.s.get_guarantee_account("GA-SCHOOL")
        self.assertIn("released_details", detail)
        self.assertIn("allowed_requests", detail)

        self.expect_error(
            lambda: self.account("GA-SCHOOL", quota=1),
            "guarantee-account-exists", 409,
        )
        self.expect_error(
            lambda: self.s.create_guarantee_account({"account_id": "GA-NEG", "quota": -1}),
            "guarantee-amount-invalid", 400,
        )
        self.expect_error(
            lambda: self.s.create_guarantee_account({"account_id": "GA-F", "quota": 1.5}),
            "guarantee-amount-invalid", 400,
        )
        self.expect_error(
            lambda: self.s.create_guarantee_account({"account_id": "GA-B", "quota": True}),
            "guarantee-amount-invalid", 400,
        )
        self.expect_error(
            lambda: self.s.get_guarantee_account("GA-MISSING"), "not_found", 404,
        )

    def test_quota_adjust_floor_is_unreleased_locked_only(self):
        self.account("GA", quota=3)
        # Single-item reservation WG01 requiring exactly 3 from GA.
        r = self.guarantee_reservation(
            "R-FLOOR", "SET-W1", start=40, end=50,
            guarantees=[{"asset_id": "WG01", "amount": 3, "account_ids": ["GA"]}],
        )
        self.assertEqual(r["status"], "confirmed")
        self.deliver_bus()  # BUS-G 10->30 carries WG01
        self.pickup("R-FLOOR", 40)
        ledger = self.s.get_guarantee_account("GA")
        self.assertEqual(ledger["locked_used"], 3)
        self.assertEqual(ledger["committed_used"], 0)

        # Lowering below the locked actual guarantee is rejected atomically.
        err = self.expect_error(
            lambda: self.s.adjust_guarantee_quota("GA", {"quota": 2}),
            "guarantee-quota-below-locked", 409,
        )
        self.assertEqual(err.details["minimum_quota"], 3)
        self.assertEqual(self.s.get_guarantee_account("GA")["quota"], 3)

        # Exactly the floor is allowed; the change triggers a replan summary.
        adjusted = self.s.adjust_guarantee_quota("GA", {"quota": 3})
        self.assertEqual(adjusted["quota"], 3)
        self.assertIn("planned_guarantee_allocation_count", adjusted["replan"])

        # Whole-group return releases the locked share; quota can go to zero.
        self.s.advance_clock({"to_minute": 50})
        ret = self.s.return_reservation("R-FLOOR")
        self.assertEqual(ret["status"], "completed")
        self.assertEqual(ret["guarantee_release"]["released_amount"], 3)
        self.assertEqual(self.s.get_guarantee_account("GA")["locked_used"], 0)
        self.s.adjust_guarantee_quota("GA", {"quota": 0})
        self.assertEqual(self.s.get_guarantee_account("GA")["quota"], 0)

    def test_quota_cut_triggers_ordered_replan_and_raise_restores(self):
        self.account("GA", quota=10)
        r_a = self.guarantee_reservation(
            "R-A", "SET-W1", start=30, end=50,
            guarantees=[{"asset_id": "WG01", "amount": 6, "account_ids": ["GA"]}],
        )
        r_b = self.guarantee_reservation(
            "R-B", "SET-W2", start=30, end=50,
            guarantees=[{"asset_id": "WG02", "amount": 4, "account_ids": ["GA"]}],
        )
        self.assertEqual(r_a["status"], "confirmed")
        self.assertEqual(r_b["status"], "confirmed")
        self.assertEqual(self.s.get_guarantee_account("GA")["committed_used"], 10)

        # Cut to 7 (above the zero locked floor, below total commitments):
        # earlier order keeps its 6; the later 4-only order drops to waiting.
        self.s.adjust_guarantee_quota("GA", {"quota": 7})
        ra = self.s.get_reservation("R-A")
        rb = self.s.get_reservation("R-B")
        self.assertEqual(ra["status"], "confirmed")
        self.assertEqual(rb["status"], "waiting")
        self.assertEqual(rb["wait_reason"], "guarantee-capacity-conflict")
        ledger = self.s.get_guarantee_account("GA")
        self.assertEqual(ledger["committed_used"], 6)
        self.assertEqual(ledger["available_quota"], 1)
        self.assertEqual([d["reservation_id"] for d in ledger["committed_details"]], ["R-A"])
        self.assertEqual(rb["guarantee"]["commitment_state"], "waiting")
        self.assertEqual(rb["guarantee"]["items"][0]["state"], "unallocated")

        # Raising the quota immediately re-commits the old later order.
        self.s.adjust_guarantee_quota("GA", {"quota": 10})
        rb2 = self.s.get_reservation("R-B")
        self.assertEqual(rb2["status"], "confirmed")
        self.assertEqual(rb2["guarantee"]["items"][0]["allocations"][0]["amount"], 4)

    # ------------------------------------------------------- commitment rules

    def test_guarantee_shortage_waits_and_occupies_nothing(self):
        self.account("GA", quota=2)
        r = self.guarantee_reservation(
            "R-SHORT", "SET-W1", start=40, end=60,
            guarantees=[{"asset_id": "WG01", "amount": 3, "account_ids": ["GA"]}],
        )
        self.assertEqual(r["status"], "waiting")
        self.assertEqual(r["wait_reason"], "guarantee-capacity-conflict")
        self.assertEqual(r["routes"], {})
        ledger = self.s.get_guarantee_account("GA")
        self.assertEqual(ledger["committed_used"], 0)
        self.assertEqual(ledger["locked_used"], 0)
        self.assertEqual(self.s.get_shuttle("BUS-G")["planned_loads"], [])
        self.assertEqual(
            self.s.list_guarantee_allocations(reservation_id="R-SHORT"), []
        )
        self.assertIn("shortfall", r["decision"]["guarantee"])

    def test_guarantee_payload_validation_and_ordinary_flow(self):
        self.account("GA", quota=10)

        def create(payload):
            return self.s.create_reservation({
                "reservation_id": "R-BAD", "combination_id": "SET-G3",
                "campus_id": "CB", "start_minute": 40, "end_minute": 80,
                "guarantees": payload,
            })

        self.expect_error(lambda: create([]), "guarantee-request-invalid", 400)
        self.expect_error(
            lambda: create([{"asset_id": "WG01", "amount": 1, "account_ids": ["GA"]}]),
            "guarantee-coverage-mismatch", 400,
        )
        self.expect_error(
            lambda: create([
                {"asset_id": "WG01", "amount": 1, "account_ids": ["GA"]},
                {"asset_id": "WG02", "amount": 1, "account_ids": ["GA"]},
                {"asset_id": "WG03", "amount": 1, "account_ids": ["GA"]},
                {"asset_id": "WG04", "amount": 1, "account_ids": ["GA"]},
            ]),
            "guarantee-asset-not-in-combination", 400,
        )
        self.expect_error(
            lambda: create([
                {"asset_id": "WG01", "amount": 1, "account_ids": ["GA"]},
                {"asset_id": "WG01", "amount": 1, "account_ids": ["GA"]},
                {"asset_id": "WG02", "amount": 1, "account_ids": ["GA"]},
                {"asset_id": "WG03", "amount": 1, "account_ids": ["GA"]},
            ]),
            "guarantee-duplicate-item", 400,
        )
        self.expect_error(
            lambda: create([
                {"asset_id": "WG01", "amount": 1, "account_ids": []},
                {"asset_id": "WG02", "amount": 1, "account_ids": ["GA"]},
                {"asset_id": "WG03", "amount": 1, "account_ids": ["GA"]},
            ]),
            "guarantee-accounts-required", 400,
        )
        self.expect_error(
            lambda: create([
                {"asset_id": "WG01", "amount": 1, "account_ids": ["GA-NOPE"]},
                {"asset_id": "WG02", "amount": 1, "account_ids": ["GA"]},
                {"asset_id": "WG03", "amount": 1, "account_ids": ["GA"]},
            ]),
            "not_found", 404,
        )

        # An ordinary reservation without guarantees keeps the original flow.
        ordinary = self.s.create_reservation({
            "reservation_id": "R-ORD", "combination_id": "SET-W1",
            "campus_id": "CB", "start_minute": 40, "end_minute": 60,
        })
        self.assertEqual(ordinary["status"], "confirmed")
        self.assertIsNone(ordinary["guarantee"])
        self.assertEqual(self.s.list_guarantee_allocations(), [])

    def test_shared_funding_global_reroute_protects_single_account_order(self):
        # The headline business shape: an earlier flexible order may use either
        # account; the later order can only use GA-SOLO.  A greedy per-order
        # first-fit could pin the earlier order on GA-SOLO and starve the
        # later one; the joint flow reconfigures un-picked sources instead.
        self.account("GA-SOLO", quota=12)
        self.account("GA-SHARED", quota=12)
        flex = self.s.create_reservation({
            "reservation_id": "RF", "combination_id": "SET-G2",
            "campus_id": "CB", "start_minute": 35, "end_minute": 60,
            "guarantees": [
                {"asset_id": "WG04", "amount": 6,
                 "account_ids": ["GA-SOLO", "GA-SHARED"]},
                {"asset_id": "WG05", "amount": 6,
                 "account_ids": ["GA-SOLO", "GA-SHARED"]},
            ],
        })
        solo = self.guarantee_reservation(
            "RG", combo="SET-G3", start=40, end=80, account="GA-SOLO")
        self.assertEqual(flex["status"], "confirmed", flex["wait_reason"])
        self.assertEqual(solo["status"], "confirmed", solo["wait_reason"])

        solo_ledger = self.s.get_guarantee_account("GA-SOLO")
        shared_ledger = self.s.get_guarantee_account("GA-SHARED")
        self.assertEqual(solo_ledger["committed_used"], 12)
        self.assertEqual(
            sorted((d["reservation_id"], d["asset_id"], d["amount"])
                   for d in solo_ledger["committed_details"]),
            [("RG", "WG01", 3), ("RG", "WG02", 4), ("RG", "WG03", 5)],
        )
        self.assertEqual(shared_ledger["committed_used"], 12)
        self.assertEqual(
            sorted((d["reservation_id"], d["asset_id"], d["amount"])
                   for d in shared_ledger["committed_details"]),
            [("RF", "WG04", 6), ("RF", "WG05", 6)],
        )
        # The single-account reservation's per-item sources are exact.
        for item, amount in zip(solo["guarantee"]["items"], (3, 4, 5)):
            self.assertEqual(item["state"], "committed")
            self.assertEqual(len(item["allocations"]), 1)
            self.assertEqual(item["allocations"][0]["account_id"], "GA-SOLO")
            self.assertEqual(item["allocations"][0]["amount"], amount)

    def test_physical_infeasibility_blocks_guaranteed_order_even_with_quota(self):
        # Isolated world: a 3-piece group and a single capacity-1 bus, with a
        # generously funded account.  Physical CSP failure must win and the
        # guarantee ledger must stay untouched.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        svc = LabService(str(Path(temp.name) / "tiny.db"))
        svc.create_class("C", "c")
        svc.create_project("C", "r", "0", "10000", project_id="P", code="P")
        for aid in ("T1", "T2", "T3"):
            svc.register_asset(aid, label=aid)
            svc.register_measurement({
                "measurement_no": f"M-{aid}", "kind": "individual", "asset_id": aid,
                "lower_g": "100", "upper_g": "100",
            })
        svc.create_campus("CA", "甲")
        svc.create_campus("CB", "乙")
        svc.create_combination("C", "P", ["T1", "T2", "T3"],
                               combination_id="SET-T", code="SET-T")
        svc.register_circulation({"campus_id": "CA", "asset_ids": ["T1", "T2", "T3"]})
        svc.create_shuttle({
            "shuttle_id": "BUS-TINY", "origin_campus_id": "CA",
            "destination_campus_id": "CB", "depart_minute": 5,
            "arrive_minute": 10, "capacity": 1,
        })
        svc.create_guarantee_account({"account_id": "GA-RICH", "quota": 100})
        r = svc.create_reservation({
            "reservation_id": "R-PHYS", "combination_id": "SET-T", "campus_id": "CB",
            "start_minute": 40, "end_minute": 80,
            "guarantees": [
                {"asset_id": "T1", "amount": 1, "account_ids": ["GA-RICH"]},
                {"asset_id": "T2", "amount": 1, "account_ids": ["GA-RICH"]},
                {"asset_id": "T3", "amount": 1, "account_ids": ["GA-RICH"]},
            ],
        })
        self.assertEqual(r["status"], "waiting")
        self.assertEqual(r["wait_reason"], "capacity-conflict")
        self.assertEqual(svc.get_guarantee_account("GA-RICH")["committed_used"], 0)

    # ------------------------------------------------------- pickup locking

    def test_pickup_locks_sources_and_never_changes_accounts(self):
        self.account("GA-SOLO", quota=12)
        r = self.guarantee_reservation("R-LOCK", combo="SET-G3", account="GA-SOLO")
        self.assertEqual(r["status"], "confirmed")

        self.deliver_bus()
        locked = self.pickup("R-LOCK", 40)
        self.assertEqual(locked["status"], "picked_up")
        self.assertEqual(locked["guarantee_lock"]["account_amounts"], {"GA-SOLO": 12})
        self.assertEqual(
            {i["asset_id"]: i["sources"] for i in locked["guarantee_lock"]["items"]},
            {
                "WG01": [{"account_id": "GA-SOLO", "amount": 3}],
                "WG02": [{"account_id": "GA-SOLO", "amount": 4}],
                "WG03": [{"account_id": "GA-SOLO", "amount": 5}],
            },
        )

        ledger = self.s.get_guarantee_account("GA-SOLO")
        self.assertEqual(ledger["locked_used"], 12)
        self.assertEqual(ledger["committed_used"], 0)
        self.assertEqual({d["asset_id"] for d in ledger["locked_details"]},
                         {"WG01", "WG02", "WG03"})

        view = self.s.get_reservation("R-LOCK")
        self.assertEqual(view["guarantee"]["commitment_state"], "locked")
        self.assertTrue(all(i["state"] == "locked" for i in view["guarantee"]["items"]))
        for item in view["guarantee"]["items"]:
            for alloc in item["allocations"]:
                self.assertEqual(alloc["phase"], "locked")
                self.assertEqual(alloc["locked_at_minute"], 40)

        # Further replans / clock moves / quota increases must not move locks.
        self.s.replan_circulation(reason="manual")
        self.s.advance_clock({"to_minute": 60})
        self.s.adjust_guarantee_quota("GA-SOLO", {"quota": 20})
        again = self.s.get_reservation("R-LOCK")
        for item in again["guarantee"]["items"]:
            self.assertEqual(item["state"], "locked")
            self.assertEqual(item["allocations"][0]["account_id"], "GA-SOLO")
            self.assertEqual(item["allocations"][0]["phase"], "locked")
        self.assertEqual(self.s.get_guarantee_account("GA-SOLO")["locked_used"], 12)

    # ------------------------------------------------------- releases

    def test_pickup_preserves_other_committed_guarantees(self):
        # One shared account line covers an earlier 6 share and a later 4 share.
        # Picking up the earlier order locks its 6; the later commitment must
        # survive the same replan with its 4 planned share intact.
        self.account("GA", quota=10)
        r1 = self.guarantee_reservation(
            "R-P1", "SET-W1", start=40, end=60,
            guarantees=[{"asset_id": "WG01", "amount": 6, "account_ids": ["GA"]}],
        )
        r2 = self.guarantee_reservation(
            "R-P2", "SET-W2", start=40, end=60,
            guarantees=[{"asset_id": "WG02", "amount": 4, "account_ids": ["GA"]}],
        )
        self.assertEqual((r1["status"], r2["status"]), ("confirmed", "confirmed"))
        self.deliver_bus()
        self.pickup("R-P1", 40)

        ledger = self.s.get_guarantee_account("GA")
        self.assertEqual(ledger["locked_used"], 6)
        self.assertEqual(ledger["committed_used"], 4)
        self.assertEqual(ledger["used_total"], 10)
        self.assertEqual(ledger["available_quota"], 0)
        r2_after = self.s.get_reservation("R-P2")
        self.assertEqual(r2_after["status"], "confirmed")
        self.assertEqual(r2_after["guarantee"]["commitment_state"], "committed")
        alloc = r2_after["guarantee"]["items"][0]["allocations"][0]
        self.assertEqual((alloc["account_id"], alloc["amount"], alloc["phase"]),
                         ("GA", 4, "planned"))

        # The later order can then be picked at the same minute and locks too.
        p2 = self.s.pickup_reservation("R-P2")
        self.assertEqual(p2["status"], "picked_up")
        ledger = self.s.get_guarantee_account("GA")
        self.assertEqual(ledger["locked_used"], 10)
        self.assertEqual(ledger["committed_used"], 0)

    def test_calibration_suspension_demotes_confirmed_guarantee_and_frees_quota(self):
        self.account("GA", quota=5)
        r = self.guarantee_reservation(
            "R-CAL-G", "SET-W1", start=40, end=80,
            guarantees=[{"asset_id": "WG01", "amount": 5, "account_ids": ["GA"]}],
        )
        self.assertEqual(r["status"], "confirmed")
        self.assertEqual(self.s.get_guarantee_account("GA")["committed_used"], 5)

        self.s.record_calibration_event({
            "asset_id": "WG01", "event_type": "expired",
            "occurred_at": "2026-12-07T09:00:00Z", "due_date": "2026-12-01",
        })
        demoted = self.s.get_reservation("R-CAL-G")
        self.assertEqual(demoted["status"], "waiting")
        self.assertEqual(demoted["wait_reason"], "combination-not-qualified")
        # The un-picked commitment is withdrawn: planned shares are reclaimed.
        self.assertEqual(self.s.get_guarantee_account("GA")["committed_used"], 0)
        self.assertEqual(self.s.list_guarantee_allocations(reservation_id="R-CAL-G"), [])

        # Restoring qualification re-protects the old order and its guarantee.
        self.s.record_calibration_event({
            "asset_id": "WG01", "event_type": "recalibrated",
            "occurred_at": "2026-12-07T12:30:00Z", "due_date": "2027-12-07",
            "measurement": {
                "measurement_no": "M-WG01", "kind": "individual", "asset_id": "WG01",
                "lower_g": "100", "upper_g": "100",
            },
        })
        restored = self.s.get_reservation("R-CAL-G")
        self.assertEqual(restored["status"], "confirmed")
        self.assertEqual(self.s.get_guarantee_account("GA")["committed_used"], 5)

    def test_normal_return_releases_whole_group_once(self):
        self.account("GA", quota=12)
        self.guarantee_reservation("R-RET", combo="SET-G3")
        self.deliver_bus()
        self.pickup("R-RET", 40)
        self.s.advance_clock({"to_minute": 80})
        ret = self.s.return_reservation("R-RET")
        self.assertEqual(ret["status"], "completed")
        self.assertEqual(ret["guarantee_release"]["released_rows"], 3)
        self.assertEqual(ret["guarantee_release"]["released_amount"], 12)
        self.assertEqual(ret["guarantee_release"]["release_reason"], "whole-return")

        ledger = self.s.get_guarantee_account("GA")
        self.assertEqual(ledger["locked_used"], 0)
        self.assertEqual(len(ledger["released_details"]), 3)
        self.assertTrue(all(d["release_reason"] == "whole-return"
                            and d["released_at_minute"] == 80
                            for d in ledger["released_details"]))
        view = self.s.get_reservation("R-RET")
        self.assertEqual(view["guarantee"]["commitment_state"], "released")
        self.assertTrue(all(i["state"] == "released" for i in view["guarantee"]["items"]))

        # Duplicate return is rejected and cannot release twice.
        self.expect_error(lambda: self.s.return_reservation("R-RET"),
                          "reservation-already-returned", 409)
        rows = self.s.list_guarantee_allocations(reservation_id="R-RET")
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["phase"] == "released" for r in rows))
        self.assertEqual(sum(r["amount"] for r in rows), 12)

    def test_loss_partial_return_clue_calibration_and_recovery_lifecycle(self):
        self.account("GA-SOLO", quota=12)
        self.guarantee_reservation("R-LOSS", combo="SET-G3", account="GA-SOLO")
        self.deliver_bus()
        self.pickup("R-LOSS", 40)
        self.assertEqual(self.s.get_guarantee_account("GA-SOLO")["locked_used"], 12)

        # Reaching the planned end minute by itself does not release anything.
        self.s.advance_clock({"to_minute": 80})
        self.assertEqual(self.s.get_guarantee_account("GA-SOLO")["locked_used"], 12)

        # Partial handback via loss registration: WG01 returned, WG02/WG03 lost.
        case = self.s.register_loss_case({
            "reservation_id": "R-LOSS", "loss_case_id": "L-G-1",
            "returned_asset_ids": ["WG01"], "lost_asset_ids": ["WG02", "WG03"],
        })
        self.assertEqual(case["guarantee_release"]["released_amount"], 3)
        ledger = self.s.get_guarantee_account("GA-SOLO")
        self.assertEqual(ledger["quota"], 12)
        self.assertEqual(ledger["locked_used"], 9)
        self.assertEqual(ledger["committed_used"], 0)
        self.assertEqual(ledger["available_quota"], 3)
        self.assertEqual(
            sorted((d["asset_id"], d["amount"]) for d in ledger["locked_details"]),
            [("WG02", 4), ("WG03", 5)],
        )
        self.assertEqual(
            [(d["asset_id"], d["amount"], d["release_reason"])
             for d in ledger["released_details"]],
            [("WG01", 3, "loss-returned")],
        )
        view = self.s.get_reservation("R-LOSS")
        states = {i["asset_id"]: i["state"] for i in view["guarantee"]["items"]}
        self.assertEqual(states, {"WG01": "released", "WG02": "locked", "WG03": "locked"})

        # Calibration suspension does not release the actual-pickup occupancy.
        self.s.record_calibration_event({
            "asset_id": "WG02", "event_type": "expired",
            "occurred_at": "2026-12-07T09:00:00Z", "due_date": "2026-12-01",
        })
        self.assertEqual(self.s.get_guarantee_account("GA-SOLO")["locked_used"], 9)

        # A first ambiguous found report (two candidates, no forced claim) is
        # only a clue: it changes nothing in the guarantee ledger.
        self.s.register_found_report({
            "report_id": "RPT-CC", "campus_id": "CC",
            "candidates": [
                {"reservation_id": "R-LOSS", "asset_id": "WG02"},
                {"reservation_id": "R-LOSS", "asset_id": "WG03"},
            ],
        })
        self.assertEqual(self.s.get_guarantee_account("GA-SOLO")["locked_used"], 9)
        self.expect_error(
            lambda: self.s.confirm_found_claim(
                "RPT-CC", {"reservation_id": "R-LOSS", "asset_id": "WG02"}),
            "claim-not-determinable", 409,
        )
        self.assertEqual(self.s.get_guarantee_account("GA-SOLO")["locked_used"], 9)

        # The floor follows the remaining locked amount: 9 is the new minimum.
        self.expect_error(
            lambda: self.s.adjust_guarantee_quota("GA-SOLO", {"quota": 8}),
            "guarantee-quota-below-locked", 409,
        )
        self.s.adjust_guarantee_quota("GA-SOLO", {"quota": 9})

        # Second report uniquely identifies WG02; the forced matching is
        # RPT-CB -> WG02, RPT-CC -> WG03.
        self.s.register_found_report({
            "report_id": "RPT-CB", "campus_id": "CB",
            "candidates": [{"reservation_id": "R-LOSS", "asset_id": "WG02"}],
        })
        matching = self.s.loss_matching()
        self.assertEqual(matching["max_matching_size"], 2)
        self.assertEqual(matching["forced_by_report"]["RPT-CB"],
                         self._loss_item_id("R-LOSS", "WG02"))
        self.assertEqual(matching["forced_by_report"]["RPT-CC"],
                         self._loss_item_id("R-LOSS", "WG03"))

        claim_w2 = self.s.confirm_found_claim(
            "RPT-CB", {"reservation_id": "R-LOSS", "asset_id": "WG02"})
        self.assertEqual(claim_w2["guarantee_release"]["released_amount"], 4)
        ledger = self.s.get_guarantee_account("GA-SOLO")
        self.assertEqual(ledger["locked_used"], 5)
        self.assertEqual([d["asset_id"] for d in ledger["locked_details"]], ["WG03"])
        # The released share is credited to the ORIGINAL account of the pickup.
        w2_rows = [r for r in self.s.list_guarantee_allocations(
            reservation_id="R-LOSS", asset_id="WG02")]
        self.assertEqual(len(w2_rows), 1)
        self.assertEqual(w2_rows[0]["account_id"], "GA-SOLO")
        self.assertEqual(w2_rows[0]["phase"], "released")
        self.assertEqual(w2_rows[0]["release_reason"], "loss-recovered")

        claim_w3 = self.s.confirm_found_claim(
            "RPT-CC", {"reservation_id": "R-LOSS", "asset_id": "WG03"})
        self.assertTrue(claim_w3["claim"]["loss_case_closed"])
        ledger = self.s.get_guarantee_account("GA-SOLO")
        self.assertEqual(ledger["locked_used"], 0)
        self.assertEqual(ledger["quota"], 9)
        self.assertEqual(ledger["available_quota"], 9)
        reasons = {(d["asset_id"], d["release_reason"]) for d in ledger["released_details"]}
        self.assertEqual(reasons, {
            ("WG01", "loss-returned"),
            ("WG02", "loss-recovered"),
            ("WG03", "loss-recovered"),
        })
        view = self.s.get_reservation("R-LOSS")
        self.assertEqual(view["guarantee"]["commitment_state"], "released")

    def _loss_item_id(self, reservation_id: str, asset_id: str) -> int:
        items = self.s.list_loss_items(reservation_id=reservation_id, asset_id=asset_id)
        self.assertEqual(len(items), 1)
        return int(items[0]["id"])

    # ------------------------------------------------------- restart / race

    def test_guarantee_state_survives_restart_and_continues(self):
        self.account("GA-SOLO", quota=12)
        self.guarantee_reservation("R-REST", account="GA-SOLO")
        # Restart right after commitment: planned shares and ledger persist.
        restarted = LabService(str(self.db_path))
        ledger = restarted.get_guarantee_account("GA-SOLO")
        self.assertEqual(ledger["committed_used"], 12)
        r = restarted.get_reservation("R-REST")
        self.assertEqual(r["status"], "confirmed")
        self.assertEqual(
            sorted((i["asset_id"], i["allocations"][0]["account_id"],
                    i["allocations"][0]["amount"]) for i in r["guarantee"]["items"]),
            [("WG01", "GA-SOLO", 3), ("WG02", "GA-SOLO", 4), ("WG03", "GA-SOLO", 5)],
        )

        # Execute the whole chain on the restarted service, then restart again
        # after the partial return and verify the locked ledger.
        restarted.advance_clock({"to_minute": 10})
        restarted.confirm_shuttle_loading("BUS-G")
        restarted.advance_clock({"to_minute": 30})
        restarted.sign_shuttle_receipt("BUS-G")
        restarted.advance_clock({"to_minute": 40})
        self.assertEqual(restarted.pickup_reservation("R-REST")["status"], "picked_up")
        restarted.advance_clock({"to_minute": 80})
        restarted.register_loss_case({
            "reservation_id": "R-REST", "loss_case_id": "L-REST",
            "returned_asset_ids": ["WG01"], "lost_asset_ids": ["WG02", "WG03"],
        })
        again = LabService(str(self.db_path))
        ledger = again.get_guarantee_account("GA-SOLO")
        self.assertEqual(ledger["locked_used"], 9)
        self.assertEqual(
            sorted((d["asset_id"], d["amount"]) for d in ledger["locked_details"]),
            [("WG02", 4), ("WG03", 5)],
        )
        self.assertEqual(
            again.get_reservation("R-REST")["guarantee"]["items"][0]["state"],
            "released",
        )

    def test_concurrent_pickup_and_quota_cut_linearize_without_overoccupancy(self):
        self.account("GA", quota=10)
        self.guarantee_reservation(
            "R-RACE", "SET-W1", start=40, end=80,
            guarantees=[{"asset_id": "WG01", "amount": 6, "account_ids": ["GA"]}],
        )
        self.deliver_bus()  # BUS-G 10->30
        self.s.advance_clock({"to_minute": 40})
        barrier = threading.Barrier(2)

        def pickup():
            barrier.wait()
            try:
                self.s.pickup_reservation("R-RACE")
                return "pickup-ok"
            except ServiceError as exc:
                return f"pickup-{exc.code}"

        def cut():
            barrier.wait()
            try:
                self.s.adjust_guarantee_quota("GA", {"quota": 5})
                return "cut-ok"
            except ServiceError as exc:
                return f"cut-{exc.code}"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda fn: fn(), [pickup, cut]))
        pickup_result, cut_result = results
        self.assertEqual(sorted(r.split("-")[0] for r in results), ["cut", "pickup"])
        ledger = self.s.get_guarantee_account("GA")
        self.assertLessEqual(ledger["locked_used"] + ledger["committed_used"],
                             ledger["quota"])
        rows = self.s.list_guarantee_allocations(reservation_id="R-RACE")
        self.assertEqual(sum(r["amount"] for r in rows if r["phase"] != "released"),
                         ledger["locked_used"] + ledger["committed_used"])
        if pickup_result == "pickup-ok":
            # Pickup won the write lock: the cut to 5 is below the 6 locked.
            self.assertEqual(cut_result, "cut-guarantee-quota-below-locked")
            self.assertEqual(ledger["locked_used"], 6)
            self.assertEqual(ledger["quota"], 10)
            self.assertEqual(self.s.get_reservation("R-RACE")["status"], "picked_up")
        else:
            # Quota cut won first and re-planned the un-picked order away.
            self.assertEqual(cut_result, "cut-ok")
            self.assertEqual(pickup_result, "pickup-reservation-not-confirmed")
            self.assertEqual(ledger["quota"], 5)
            self.assertEqual(ledger["locked_used"], 0)
            self.assertEqual(self.s.get_reservation("R-RACE")["status"], "waiting")

    def test_concurrent_duplicate_return_releases_guarantee_once(self):
        self.account("GA", quota=5)
        self.guarantee_reservation(
            "R-DUP", "SET-W1", start=40, end=80,
            guarantees=[{"asset_id": "WG01", "amount": 5, "account_ids": ["GA"]}],
        )
        self.deliver_bus()
        self.pickup("R-DUP", 40)
        self.s.advance_clock({"to_minute": 80})
        barrier = threading.Barrier(5)

        def return_once():
            barrier.wait()
            try:
                self.s.return_reservation("R-DUP")
                return "ok"
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: return_once(), range(5)))
        self.assertEqual(results.count("ok"), 1, results)
        self.assertTrue(all(code == "reservation-already-returned"
                            for code in results if code != "ok"), results)
        ledger = self.s.get_guarantee_account("GA")
        self.assertEqual(ledger["locked_used"], 0)
        rows = self.s.list_guarantee_allocations(reservation_id="R-DUP")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["phase"], "released")
        self.assertEqual(rows[0]["amount"], 5)


class GuaranteeSolverTests(unittest.TestCase):
    def test_split_flow_is_deterministic_and_capacity_respecting(self):
        assignment, diag = solve_guarantee_allocation(
            quotas={"A": 3, "B": 3}, locked_usage={},
            requests=[("R1", [{"asset_id": "W1", "amount": 5,
                               "account_ids": ["A", "B"]}])],
        )
        self.assertIsNotNone(assignment, diag)
        self.assertEqual(sum(assignment.values()), 5)
        per_account = {"A": 0, "B": 0}
        for (_, _, acct), amount in assignment.items():
            per_account[acct] += amount
        self.assertLessEqual(per_account["A"], 3)
        self.assertLessEqual(per_account["B"], 3)
        # Deterministic edge order fills the first allowed account first.
        self.assertEqual(assignment, {("R1", "W1", "A"): 3,
                                       ("R1", "W1", "B"): 2})

    def test_joint_flow_reroutes_flexible_order_away_from_exclusive_account(self):
        assignment, diag = solve_guarantee_allocation(
            quotas={"GA-SOLO": 12, "GA-SHARED": 12}, locked_usage={},
            requests=[
                ("RF", [
                    {"asset_id": "W4", "amount": 6,
                     "account_ids": ["GA-SOLO", "GA-SHARED"]},
                    {"asset_id": "W5", "amount": 6,
                     "account_ids": ["GA-SOLO", "GA-SHARED"]},
                ]),
                ("RG", [
                    {"asset_id": "W1", "amount": 3, "account_ids": ["GA-SOLO"]},
                    {"asset_id": "W2", "amount": 4, "account_ids": ["GA-SOLO"]},
                    {"asset_id": "W3", "amount": 5, "account_ids": ["GA-SOLO"]},
                ]),
            ],
        )
        self.assertIsNotNone(assignment, diag)
        solo = {key[1]: amount for key, amount in assignment.items()
                if key[2] == "GA-SOLO" and key[0] == "RG"}
        self.assertEqual(solo, {"W1": 3, "W2": 4, "W3": 5})
        self.assertEqual(
            sum(amount for key, amount in assignment.items()
                if key[2] == "GA-SOLO"),
            12,
        )
        self.assertEqual(
            sum(amount for key, amount in assignment.items()
                if key[2] == "GA-SHARED"),
            12,
        )

    def test_infeasible_and_locked_capacity(self):
        assignment, diag = solve_guarantee_allocation(
            quotas={"A": 2}, locked_usage={},
            requests=[("R", [{"asset_id": "W1", "amount": 3, "account_ids": ["A"]}])],
        )
        self.assertIsNone(assignment)
        self.assertEqual(diag["shortfall"], 1)

        assignment, _ = solve_guarantee_allocation(
            quotas={"A": 10}, locked_usage={"A": 7},
            requests=[("R", [{"asset_id": "W1", "amount": 3, "account_ids": ["A"]}])],
        )
        self.assertIsNotNone(assignment)
        assignment, diag = solve_guarantee_allocation(
            quotas={"A": 10}, locked_usage={"A": 8},
            requests=[("R", [{"asset_id": "W1", "amount": 3, "account_ids": ["A"]}])],
        )
        self.assertIsNone(assignment)
        self.assertEqual(diag["account_residual"]["A"], 2)


class GuaranteeHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "guarantee_http.db"
        self.service = LabService(str(self.db_path))
        self.server = create_server(self.service, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self._seed()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()

    def _seed(self) -> None:
        self.request("POST", "/api/classes", {"class_id": "C1", "name": "担保HTTP校"})
        self.request("POST", "/api/projects", {
            "class_id": "C1", "project_id": "P1", "code": "P1",
            "name": "课题", "min_mass_g": "0", "max_mass_g": "10000",
        })
        self.request("POST", "/api/assets", {"asset_id": "WG1"})
        self.request("POST", "/api/measurements", {
            "measurement_no": "M-WG1", "kind": "individual", "asset_id": "WG1",
            "lower_g": "100", "upper_g": "100",
        })
        self.request("POST", "/api/combinations", {
            "class_id": "C1", "project_id": "P1", "asset_ids": ["WG1"],
            "combination_id": "SET1", "code": "SET1",
        })
        self.request("POST", "/api/campuses", {"campus_id": "CA", "name": "甲"})
        self.request("POST", "/api/campuses", {"campus_id": "CB", "name": "乙"})
        self.request("POST", "/api/circulation/register",
                     {"campus_id": "CA", "asset_ids": ["WG1"]})
        self.request("POST", "/api/shuttles", {
            "shuttle_id": "B1", "origin_campus_id": "CA",
            "destination_campus_id": "CB", "depart_minute": 5,
            "arrive_minute": 10, "capacity": 2,
        })

    def request(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_account_quota_reservation_and_ledger(self):
        status, acc = self.request("POST", "/api/guarantee-accounts", {
            "account_id": "GA-HTTP", "name": "HTTP 担保账", "quota": 5,
        })
        self.assertEqual(status, 201, acc)
        self.assertEqual(acc["quota"], 5)

        status, adjusted = self.request("POST", "/api/guarantee-accounts/GA-HTTP/quota",
                                        {"quota": 8})
        self.assertEqual(status, 200, adjusted)
        self.assertEqual(adjusted["quota"], 8)
        self.assertIn("replan", adjusted)

        status, res = self.request("POST", "/api/reservations", {
            "reservation_id": "R-HTTP", "combination_id": "SET1", "campus_id": "CB",
            "start_minute": 20, "end_minute": 40,
            "guarantees": [{"asset_id": "WG1", "amount": 6, "account_ids": ["GA-HTTP"]}],
        })
        # quota 8 < required 6? 6 <= 8 -> confirmed.
        self.assertEqual(status, 201, res)
        self.assertEqual(res["status"], "confirmed", res)
        self.assertEqual(res["guarantee"]["items"][0]["allocations"][0]["amount"], 6)

        status, accounts = self.request("GET", "/api/guarantee-accounts")
        self.assertEqual(status, 200)
        ga = next(a for a in accounts if a["account_id"] == "GA-HTTP")
        self.assertEqual(ga["committed_used"], 6)
        self.assertEqual(ga["available_quota"], 2)
        self.assertEqual([d["asset_id"] for d in ga["committed_details"]], ["WG1"])

        status, detail = self.request("GET", "/api/guarantee-accounts/GA-HTTP")
        self.assertEqual(status, 200)
        self.assertEqual(detail["quota"], 8)
        self.assertTrue(detail["allowed_requests"])

        status, overview = self.request("GET", "/api/guarantee/overview")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(overview["totals"]["account_count"], 1)

        status, allocs = self.request("GET", "/api/guarantee-allocations?reservation_id=R-HTTP")
        self.assertEqual(status, 200)
        self.assertEqual(len(allocs), 1)
        self.assertEqual(allocs[0]["phase"], "planned")

        # Error shapes.
        status, missing = self.request("POST", "/api/guarantee-accounts/GA-NOPE/quota",
                                       {"quota": 1})
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"]["code"], "not_found")
        status, bad = self.request("POST", "/api/guarantee-accounts",
                                    {"account_id": "GA-HTTP", "quota": 1})
        self.assertEqual(status, 409)
        self.assertEqual(bad["error"]["code"], "guarantee-account-exists")
        status, bad_quota = self.request("POST", "/api/guarantee-accounts/GA-HTTP/quota",
                                         {"quota": -3})
        self.assertEqual(status, 400)
        self.assertEqual(bad_quota["error"]["code"], "guarantee-amount-invalid")

        # Full handoff over HTTP: deliver, pickup locks, then partial-free
        # floor is visible in the account ledger after a whole return.
        self.request("POST", "/api/clock/advance", {"to_minute": 5})
        status, loaded = self.request("POST", "/api/shuttles/B1/confirm-loading", {})
        self.assertEqual(status, 200, loaded)
        self.request("POST", "/api/clock/advance", {"to_minute": 10})
        self.request("POST", "/api/shuttles/B1/sign", {})
        self.request("POST", "/api/clock/advance", {"to_minute": 20})
        status, picked = self.request("POST", "/api/reservations/R-HTTP/pickup", {})
        self.assertEqual(status, 200, picked)
        self.assertEqual(picked["guarantee_lock"]["locked_allocation_rows"], 1)
        status, ledger = self.request("GET", "/api/guarantee-accounts/GA-HTTP")
        self.assertEqual(ledger["locked_used"], 6)
        self.assertEqual(ledger["committed_used"], 0)

        # Lowering below the locked 6 over HTTP is a 409 with the floor detail.
        status, floor_err = self.request(
            "POST", "/api/guarantee-accounts/GA-HTTP/quota", {"quota": 4})
        self.assertEqual(status, 409)
        self.assertEqual(floor_err["error"]["code"], "guarantee-quota-below-locked")
        self.assertEqual(floor_err["error"]["details"]["minimum_quota"], 6)

        self.request("POST", "/api/clock/advance", {"to_minute": 40})
        status, returned = self.request("POST", "/api/reservations/R-HTTP/return", {})
        self.assertEqual(status, 200, returned)
        status, ledger = self.request("GET", "/api/guarantee-accounts/GA-HTTP")
        self.assertEqual(ledger["locked_used"], 0)
        self.assertEqual(ledger["released_details"][0]["release_reason"], "whole-return")


if __name__ == "__main__":
    unittest.main()
