"""Tests for cross-campus shuttle borrowing, planning and handoffs."""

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
from weight_lab.service import LabService, ServiceError


class CirculationServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "circ.db"
        self.s = LabService(str(self.db_path))
        self._seed_org()

    def tearDown(self) -> None:
        self.temp.cleanup()

    # ------------------------------------------------------------- helpers

    def _seed_org(self) -> None:
        self.s.create_class("CLASS-X", "跨校演示学校")
        self.s.create_project(
            "CLASS-X", "宽量程课题", "0", "10000",
            project_id="P-X", code="P-X",
        )
        for i in range(1, 9):
            aid = f"W{i}"
            self.s.register_asset(aid, label=f"砝码 {aid}", nominal_mass_g="100")
            self.s.register_measurement({
                "measurement_no": f"M-{aid}",
                "kind": "individual",
                "asset_id": aid,
                "lower_g": "100",
                "upper_g": "100",
            })
        self.s.create_campus("CAMP-A", "甲校区总库")
        self.s.create_campus("CAMP-B", "乙校区实验室")
        self.s.create_campus("CAMP-C", "丙校区中转")
        self.s.create_campus("CAMP-D", "丁校区起点")
        self.s.create_combination(
            "CLASS-X", "P-X", ["W4", "W5"], combination_id="SET-P", code="SET-P"
        )
        self.s.create_combination(
            "CLASS-X", "P-X", ["W1", "W2", "W3"], combination_id="SET-X1", code="SET-X1"
        )
        self.s.create_combination(
            "CLASS-X", "P-X", ["W6", "W7"], combination_id="SET-Y", code="SET-Y"
        )

    def register(self, asset_ids, campus="CAMP-A"):
        return self.s.register_circulation({"campus_id": campus, "asset_ids": asset_ids})

    def shuttle(self, sid, origin, dest, depart, arrive, capacity):
        return self.s.create_shuttle({
            "shuttle_id": sid,
            "origin_campus_id": origin,
            "destination_campus_id": dest,
            "depart_minute": depart,
            "arrive_minute": arrive,
            "capacity": capacity,
        })

    def reservation(self, rid, combo, campus, start, end):
        return self.s.create_reservation({
            "reservation_id": rid,
            "combination_id": combo,
            "campus_id": campus,
            "start_minute": start,
            "end_minute": end,
        })

    def expect_error(self, fn, code: str, status: int | None = None):
        with self.assertRaises(ServiceError) as ctx:
            fn()
        self.assertEqual(ctx.exception.code, code, ctx.exception)
        if status is not None:
            self.assertEqual(ctx.exception.status, status)
        return ctx.exception

    # --------------------------------------------------------------- clock

    def test_clock_starts_at_zero_and_moves_only_forward(self):
        self.assertEqual(self.s.get_clock()["minute"], 0)
        out = self.s.advance_clock({"minutes": 5})
        self.assertEqual(out["clock"]["minute"], 5)
        self.assertEqual(self.s.get_clock()["minute"], 5)
        out = self.s.advance_clock({"to_minute": 12})
        self.assertEqual(out["clock"]["minute"], 12)
        self.expect_error(
            lambda: self.s.advance_clock({"to_minute": 11}),
            "clock-movement-backwards", 400,
        )
        self.expect_error(
            lambda: self.s.advance_clock({"minutes": -1}),
            "clock-movement-backwards", 400,
        )
        self.expect_error(lambda: self.s.advance_clock({}), "bad_request", 400)

    # --------------------------------------------------------- registration

    def test_registration_rules_and_idempotency(self):
        out = self.register(["W1", "W2"])
        self.assertEqual(out["registered_asset_ids"], ["W1", "W2"])
        self.assertEqual(self.s.asset_location("W1")["location"]["kind"], "at_campus")
        self.assertEqual(self.s.asset_location("W1")["location"]["campus_id"], "CAMP-A")

        # Repeated registration of the same start campus does not double-register.
        again = self.register(["W1", "W2"])
        self.assertEqual(again["registered_asset_ids"], [])
        self.assertEqual(len(again["already_registered"]), 2)
        events = self.s.asset_location("W1")["timeline"]
        self.assertEqual([e["kind"] for e in events].count("registered"), 1)

        # A different starting campus is rejected.
        self.expect_error(
            lambda: self.register(["W1"], campus="CAMP-B"),
            "circulation-campus-conflict", 409,
        )

        # An asset with an open old-style issue cannot join circulation.
        self.s.register_issue({
            "class_id": "CLASS-X", "asset_ids": ["W3"],
            "occurred_at": "2026-12-07T09:00:00Z",
        })
        self.expect_error(lambda: self.register(["W3"]), "asset-has-open-issue", 409)

        # Unknown asset is a 404.
        self.expect_error(lambda: self.register(["W-NOPE"]), "not_found", 404)

    def test_circulating_assets_cannot_use_old_issue_or_return(self):
        self.register(["W1"])
        self.expect_error(
            lambda: self.s.register_issue({"class_id": "CLASS-X", "asset_ids": ["W1"]}),
            "asset-in-cross-circulation", 409,
        )
        # Old return entry is also guarded when it would touch a circulating line.
        # W1 has no old issue line, so the return selector finds nothing; the
        # guard path is exercised via a circulating asset that has closed lines.
        self.s.register_issue({
            "class_id": "CLASS-X", "asset_ids": ["W2"],
            "occurred_at": "2026-12-07T09:00:00Z",
        })
        self.s.register_return({
            "class_id": "CLASS-X", "asset_ids": ["W2"],
            "occurred_at": "2026-12-07T10:00:00Z",
        })
        # W2 is now returned (no open issue) and can register.
        self.register(["W2"])
        # No open old lines exist for W2, so the old return reports "not found"
        # rather than bypassing anything.
        self.expect_error(
            lambda: self.s.register_return({"class_id": "CLASS-X", "asset_ids": ["W2"]}),
            "bad_request", 400,
        )

    # ------------------------------------------------------------- shuttles

    def test_shuttle_validation(self):
        self.register(["W1"])
        self.expect_error(
            lambda: self.shuttle("B1", "CAMP-A", "CAMP-A", 10, 20, 2),
            "bad_request", 400,
        )
        self.expect_error(
            lambda: self.shuttle("B1", "CAMP-A", "CAMP-B", 20, 10, 2),
            "shuttle-time-invalid", 400,
        )
        self.expect_error(
            lambda: self.shuttle("B1", "CAMP-A", "CAMP-B", 10, 20, 0),
            "bad_request", 400,
        )
        # Clock is still 0; a departure before the shuttle registration minute
        # is impossible once the clock has advanced past it.
        self.s.advance_clock({"to_minute": 15})
        self.expect_error(
            lambda: self.shuttle("B1", "CAMP-A", "CAMP-B", 10, 20, 2),
            "departure-before-registration", 400,
        )
        ok = self.shuttle("B2", "CAMP-A", "CAMP-B", 20, 30, 2)
        self.assertEqual(ok["state"], "planned")
        self.expect_error(
            lambda: self.shuttle("B2", "CAMP-A", "CAMP-B", 21, 31, 2),
            "shuttle-exists", 409,
        )

    def test_confirm_and_sign_gates_and_single_confirmation(self):
        self.register(["W1"])
        self.s.create_combination(
            "CLASS-X", "P-X", ["W1"], combination_id="SET-W1", code="SET-W1"
        )
        self.shuttle("BUS1", "CAMP-A", "CAMP-B", 10, 20, 4)
        self.reservation("R-GATE", "SET-W1", "CAMP-B", 30, 50)
        # Before departure minute.
        self.expect_error(
            lambda: self.s.confirm_shuttle_loading("BUS1"),
            "departure-not-reached", 409,
        )
        # Signing before loading confirmation is rejected.
        self.expect_error(
            lambda: self.s.sign_shuttle_receipt("BUS1"),
            "loading-not-confirmed", 409,
        )
        self.s.advance_clock({"to_minute": 10})
        confirmed = self.s.confirm_shuttle_loading("BUS1")
        self.assertEqual(confirmed["confirmed_asset_ids"], ["W1"])
        # Once only.
        self.expect_error(
            lambda: self.s.confirm_shuttle_loading("BUS1"),
            "shuttle-already-confirmed", 409,
        )
        # Signing before planned arrival.
        self.expect_error(
            lambda: self.s.sign_shuttle_receipt("BUS1"),
            "arrival-not-reached", 409,
        )
        self.s.advance_clock({"to_minute": 20})
        signed = self.s.sign_shuttle_receipt("BUS1")
        self.assertEqual(signed["receipt"]["signed_at_minute"], 20)
        self.assertEqual(self.s.asset_location("W1")["location"]["kind"], "at_campus")
        self.assertEqual(self.s.asset_location("W1")["location"]["campus_id"], "CAMP-B")
        self.expect_error(
            lambda: self.s.sign_shuttle_receipt("BUS1"),
            "shuttle-already-signed", 409,
        )

    # --------------------------------------------- scenario 1: bypass full bus

    def test_bypass_full_direct_bus_with_transfer_and_full_handoff(self):
        self.register(["W1", "W2", "W3", "W4", "W5"])
        self.shuttle("BUS-DIRECT", "CAMP-A", "CAMP-B", 10, 30, 2)
        self.shuttle("BUS-VIA-CA", "CAMP-A", "CAMP-C", 5, 15, 4)
        self.shuttle("BUS-CB", "CAMP-C", "CAMP-B", 20, 28, 4)

        r0 = self.reservation("R0", "SET-P", "CAMP-B", 35, 55)
        r1 = self.reservation("R1", "SET-X1", "CAMP-B", 40, 70)
        self.assertEqual(r0["status"], "confirmed")
        self.assertEqual(r1["status"], "confirmed")

        direct = {row["asset_id"] for row in self.s.get_shuttle("BUS-DIRECT")["planned_loads"]}
        via_ca = {row["asset_id"] for row in self.s.get_shuttle("BUS-VIA-CA")["planned_loads"]}
        cb = {row["asset_id"] for row in self.s.get_shuttle("BUS-CB")["planned_loads"]}
        # The earlier 2-piece order takes the capacity-2 direct bus (full);
        # the 3-piece group is routed A->C->B around it.
        self.assertEqual(direct, {"W4", "W5"})
        self.assertEqual(via_ca, {"W1", "W2", "W3"})
        self.assertEqual(cb, {"W1", "W2", "W3"})
        self.assertEqual(r1["routes"]["W1"][0]["shuttle_id"], "BUS-VIA-CA")
        self.assertEqual(r1["routes"]["W1"][-1]["shuttle_id"], "BUS-CB")

        # Gate: pickup before the start minute.
        self.expect_error(lambda: self.s.pickup_reservation("R0"), "pickup-before-start", 409)

        # Execute the A->C transfer leg at minute 5.
        self.s.advance_clock({"to_minute": 5})
        c1 = self.s.confirm_shuttle_loading("BUS-VIA-CA")
        self.assertEqual(set(c1["confirmed_asset_ids"]), {"W1", "W2", "W3"})

        # Direct leg at minute 10; attempt early sign is rejected.
        self.s.advance_clock({"to_minute": 10})
        c0 = self.s.confirm_shuttle_loading("BUS-DIRECT")
        self.assertEqual(set(c0["confirmed_asset_ids"]), {"W4", "W5"})
        self.expect_error(
            lambda: self.s.sign_shuttle_receipt("BUS-DIRECT"),
            "arrival-not-reached", 409,
        )

        # Sign the first transfer at its planned arrival 15, load the C->B
        # connection at 20 and sign it at 28.
        self.s.advance_clock({"to_minute": 15})
        self.s.sign_shuttle_receipt("BUS-VIA-CA")
        self.s.advance_clock({"to_minute": 20})
        c2 = self.s.confirm_shuttle_loading("BUS-CB")
        self.assertEqual(set(c2["confirmed_asset_ids"]), {"W1", "W2", "W3"})
        self.s.advance_clock({"to_minute": 28})
        self.s.sign_shuttle_receipt("BUS-CB")
        self.s.advance_clock({"to_minute": 30})
        self.s.sign_shuttle_receipt("BUS-DIRECT")

        # Whole groups have arrived at CAMP-B.
        for aid in ("W1", "W2", "W3", "W4", "W5"):
            loc = self.s.asset_location(aid)["location"]
            self.assertEqual(loc["kind"], "at_campus", aid)
            self.assertEqual(loc["campus_id"], "CAMP-B", aid)

        self.s.advance_clock({"to_minute": 35})
        p0 = self.s.pickup_reservation("R0")
        self.assertEqual(p0["status"], "picked_up")
        # Return before planned end is rejected.
        self.expect_error(lambda: self.s.return_reservation("R0"), "return-before-end", 409)

        self.s.advance_clock({"to_minute": 40})
        p1 = self.s.pickup_reservation("R1")
        self.assertEqual(p1["status"], "picked_up")

        self.s.advance_clock({"to_minute": 55})
        done0 = self.s.return_reservation("R0")
        self.assertEqual(done0["status"], "completed")
        self.expect_error(lambda: self.s.return_reservation("R0"),
                          "reservation-already-returned", 409)
        self.s.advance_clock({"to_minute": 70})
        done1 = self.s.return_reservation("R1")
        self.assertEqual(done1["status"], "completed")
        # After real return the weights remain at the use campus.
        self.assertEqual(self.s.asset_location("W1")["location"]["campus_id"], "CAMP-B")

    def test_group_larger_than_bus_capacity_without_alternative_waits(self):
        self.register(["W1", "W2", "W3"])
        self.shuttle("BUS-SOLO", "CAMP-A", "CAMP-B", 10, 20, 2)
        r = self.reservation("R-BIG", "SET-X1", "CAMP-B", 30, 60)
        self.assertEqual(r["status"], "waiting")
        self.assertEqual(r["wait_reason"], "capacity-conflict")
        self.assertEqual(self.s.get_shuttle("BUS-SOLO")["planned_loads"], [])

    # ----------------------------- scenario 2: late receipt breaks connection

    def test_late_sign_blocks_connection_then_recovers_via_alternate(self):
        self.register(["W6", "W7"], campus="CAMP-D")
        self.shuttle("BUS-Y1", "CAMP-D", "CAMP-C", 100, 108, 4)
        self.shuttle("BUS-Y2", "CAMP-C", "CAMP-B", 110, 118, 4)
        self.shuttle("BUS-Y3", "CAMP-C", "CAMP-B", 120, 124, 4)
        r2 = self.reservation("R2", "SET-Y", "CAMP-B", 125, 150)
        r3 = self.reservation("R3", "SET-Y", "CAMP-B", 150, 180)
        self.assertEqual(r2["status"], "confirmed")
        self.assertEqual(r3["status"], "confirmed")
        self.assertEqual([l["shuttle_id"] for l in r2["routes"]["W6"]],
                         ["BUS-Y1", "BUS-Y2"])

        self.s.advance_clock({"to_minute": 100})
        loaded = self.s.confirm_shuttle_loading("BUS-Y1")
        self.assertEqual(set(loaded["confirmed_asset_ids"]), {"W6", "W7"})

        # Clock reaches the planned arrival 108 but the destination has not
        # signed: the in-transit group is frozen out of planning.
        self.s.advance_clock({"to_minute": 108})
        crisis2 = self.s.get_reservation("R2")
        crisis3 = self.s.get_reservation("R3")
        self.assertEqual(crisis2["status"], "waiting")
        self.assertEqual(crisis2["wait_reason"], "asset-blocked")
        self.assertIn("W6", crisis2["decision"]["blocked_assets"])
        self.assertEqual(crisis3["status"], "waiting")
        self.assertEqual(crisis3["wait_reason"], "asset-blocked")
        loc = self.s.asset_location("W6")["location"]
        self.assertEqual(loc["kind"], "in_transit")
        self.assertEqual(loc["shuttle_id"], "BUS-Y1")
        self.assertEqual(loc["status_hint"], "arrived-awaiting-receipt")
        self.assertEqual(self.s.get_shuttle("BUS-Y2")["planned_loads"], [])

        # Late whole-vehicle receipt at 115; the scheduled connection Y2 (110)
        # has already departed unconfirmed, so replan picks Y3 (120->124).
        self.s.advance_clock({"to_minute": 115})
        signed = self.s.sign_shuttle_receipt("BUS-Y1")
        self.assertEqual(signed["receipt"]["signed_at_minute"], 115)
        recovered2 = self.s.get_reservation("R2")
        recovered3 = self.s.get_reservation("R3")
        self.assertEqual(recovered2["status"], "confirmed")
        self.assertEqual(recovered3["status"], "confirmed")
        self.assertEqual([l["shuttle_id"] for l in recovered2["routes"]["W6"]], ["BUS-Y3"])
        self.assertEqual([l["shuttle_id"] for l in recovered2["routes"]["W7"]], ["BUS-Y3"])

        # Complete the recovered chain and the same-minute back-to-back order.
        self.s.advance_clock({"to_minute": 120})
        self.s.confirm_shuttle_loading("BUS-Y3")
        self.s.advance_clock({"to_minute": 124})
        self.s.sign_shuttle_receipt("BUS-Y3")
        self.s.advance_clock({"to_minute": 125})
        self.assertEqual(self.s.pickup_reservation("R2")["status"], "picked_up")
        self.s.advance_clock({"to_minute": 150})
        self.assertEqual(self.s.return_reservation("R2")["status"], "completed")
        # Same-minute handoff: R3 starts exactly when R2 ends, same campus.
        self.assertEqual(self.s.pickup_reservation("R3")["status"], "picked_up")
        self.assertEqual(self.s.asset_location("W6")["location"]["kind"], "in_use")
        self.s.advance_clock({"to_minute": 180})
        self.assertEqual(self.s.return_reservation("R3")["status"], "completed")

    # ------------------------------------------------- selection / lifecycle

    def test_cancel_earlier_order_frees_capacity_for_waiting_order(self):
        self.register(["W1", "W2"])
        self.shuttle("BUS-ONE", "CAMP-A", "CAMP-B", 10, 20, 1)
        self.s.create_combination(
            "CLASS-X", "P-X", ["W1"], combination_id="SET-W1", code="SET-W1"
        )
        self.s.create_combination(
            "CLASS-X", "P-X", ["W2"], combination_id="SET-W2", code="SET-W2"
        )
        ra = self.reservation("RA", "SET-W1", "CAMP-B", 30, 40)
        rb = self.reservation("RB", "SET-W2", "CAMP-B", 30, 40)
        self.assertEqual(ra["status"], "confirmed")
        self.assertEqual(rb["status"], "waiting")
        self.assertEqual(rb["wait_reason"], "capacity-conflict")

        cancelled = self.s.cancel_reservation("RA", {"reason": "老师改期"})
        self.assertEqual(cancelled["status"], "cancelled")
        rb_after = self.s.get_reservation("RB")
        self.assertEqual(rb_after["status"], "confirmed")
        self.assertEqual(rb_after["routes"]["W2"][0]["shuttle_id"], "BUS-ONE")
        self.expect_error(lambda: self.s.cancel_reservation("RA"),
                          "reservation-not-cancellable", 409)

    def test_overlapping_windows_for_same_asset_are_rejected_by_greedy(self):
        self.register(["W6", "W7"], campus="CAMP-A")
        self.shuttle("BUS-Z", "CAMP-A", "CAMP-B", 5, 10, 4)
        r_first = self.reservation("RF", "SET-Y", "CAMP-B", 20, 40)
        r_overlap = self.reservation("RO", "SET-Y", "CAMP-B", 30, 50)
        self.assertEqual(r_first["status"], "confirmed")
        self.assertEqual(r_overlap["status"], "waiting")
        self.assertEqual(r_overlap["wait_reason"], "usage-overlap")

    def test_unpicked_reservation_expires_after_start_minute(self):
        self.register(["W1"])
        self.shuttle("BUS-E", "CAMP-A", "CAMP-B", 5, 10, 1)
        self.s.create_combination(
            "CLASS-X", "P-X", ["W1"], combination_id="SET-W1", code="SET-W1"
        )
        r = self.reservation("RE", "SET-W1", "CAMP-B", 10, 30)
        self.assertEqual(r["status"], "confirmed")
        # Advance past the pickup minute without any pickup.
        self.s.advance_clock({"to_minute": 11})
        expired = self.s.get_reservation("RE")
        self.assertEqual(expired["status"], "expired")
        self.assertEqual(expired["wait_reason"], "pickup-window-passed")
        self.expect_error(lambda: self.s.cancel_reservation("RE"),
                          "reservation-not-cancellable", 409)
        self.expect_error(lambda: self.s.pickup_reservation("RE"),
                          "reservation-not-confirmed", 409)

    def test_calibration_suspension_demotes_order_and_recovery_restores(self):
        self.s.create_class("CLASS-CAL", "校准班")
        self.s.create_project("CLASS-CAL", "精确课题", "100", "100",
                              project_id="P-CAL", code="P-CAL")
        self.s.register_asset("W-CAL", label="校准砝码", nominal_mass_g="100")
        self.s.register_measurement({
            "measurement_no": "M-W-CAL", "kind": "individual", "asset_id": "W-CAL",
            "lower_g": "100", "upper_g": "100",
        })
        self.s.create_campus("CAMP-A2", "甲")
        self.s.create_campus("CAMP-B2", "乙")
        self.s.create_combination("CLASS-CAL", "P-CAL", ["W-CAL"],
                                   combination_id="SET-CAL", code="SET-CAL")
        self.register(["W-CAL"], campus="CAMP-A2")
        self.shuttle("BUS-CAL", "CAMP-A2", "CAMP-B2", 5, 10, 1)
        r = self.s.create_reservation({
            "reservation_id": "R-CAL", "combination_id": "SET-CAL",
            "campus_id": "CAMP-B2", "start_minute": 20, "end_minute": 40,
        })
        self.assertEqual(r["status"], "confirmed")
        self.s.advance_clock({"to_minute": 5})
        self.s.confirm_shuttle_loading("BUS-CAL")
        self.s.advance_clock({"to_minute": 10})
        self.s.sign_shuttle_receipt("BUS-CAL")

        # Calibration expiry suspends the combination and the order loses its
        # selection even though the physical location is unchanged.
        self.s.record_calibration_event({
            "asset_id": "W-CAL", "event_type": "expired",
            "occurred_at": "2026-12-07T12:00:00Z", "due_date": "2026-12-01",
        })
        r = self.s.get_reservation("R-CAL")
        self.assertEqual(r["status"], "waiting")
        self.assertEqual(r["wait_reason"], "combination-not-qualified")
        self.assertFalse(r["qualification_current"])
        self.assertEqual(self.s.asset_location("W-CAL")["location"]["campus_id"], "CAMP-B2")

        # At the pickup minute the unqualified order cannot be picked.
        self.s.advance_clock({"to_minute": 20})
        self.expect_error(lambda: self.s.pickup_reservation("R-CAL"),
                          "reservation-not-confirmed", 409)

        # Recalibration with fresh exact evidence restores qualification and
        # the old order is re-protected (it was never cancelled).
        self.s.record_calibration_event({
            "asset_id": "W-CAL", "event_type": "recalibrated",
            "occurred_at": "2026-12-07T12:30:00Z", "due_date": "2027-12-07",
            "measurement": {
                "measurement_no": "M-W-CAL", "kind": "individual", "asset_id": "W-CAL",
                "lower_g": "100", "upper_g": "100",
            },
        })
        r = self.s.get_reservation("R-CAL")
        self.assertEqual(r["status"], "confirmed")
        self.assertTrue(r["qualification_current"])
        picked = self.s.pickup_reservation("R-CAL")
        self.assertEqual(picked["status"], "picked_up")
        self.s.advance_clock({"to_minute": 40})
        self.assertEqual(self.s.return_reservation("R-CAL")["status"], "completed")

    # ------------------------------------------------------------- restart

    def test_state_survives_restart_and_operations_continue(self):
        self.register(["W1"])
        self.shuttle("BUS-REST", "CAMP-A", "CAMP-B", 10, 20, 1)
        self.s.create_combination(
            "CLASS-X", "P-X", ["W1"], combination_id="SET-W1", code="SET-W1"
        )
        self.reservation("R-REST", "SET-W1", "CAMP-B", 30, 50)
        self.s.advance_clock({"to_minute": 10})
        self.s.confirm_shuttle_loading("BUS-REST")

        restarted = LabService(str(self.db_path))
        self.assertEqual(restarted.get_clock()["minute"], 10)
        shuttle = restarted.get_shuttle("BUS-REST")
        self.assertTrue(shuttle["loading_confirmed"])
        self.assertEqual(shuttle["confirmed_asset_ids"], ["W1"])
        r = restarted.get_reservation("R-REST")
        self.assertEqual(r["status"], "confirmed")
        self.assertEqual(restarted.asset_location("W1")["location"]["kind"], "in_transit")

        restarted.advance_clock({"to_minute": 20})
        restarted.sign_shuttle_receipt("BUS-REST")
        self.assertEqual(restarted.asset_location("W1")["location"]["campus_id"], "CAMP-B")

    # ---------------------------------------------------------- concurrency

    def test_concurrent_duplicate_confirm_has_single_winner(self):
        self.register(["W1"])
        self.s.create_combination(
            "CLASS-X", "P-X", ["W1"], combination_id="SET-W1", code="SET-W1"
        )
        self.shuttle("BUS-RACE", "CAMP-A", "CAMP-B", 10, 20, 4)
        self.reservation("R-RACE", "SET-W1", "CAMP-B", 30, 50)
        self.s.advance_clock({"to_minute": 10})

        barrier = threading.Barrier(5)

        def confirm():
            barrier.wait()
            try:
                self.s.confirm_shuttle_loading("BUS-RACE")
                return "ok"
            except ServiceError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: confirm(), range(5)))
        self.assertEqual(results.count("ok"), 1, results)
        self.assertTrue(all(code == "shuttle-already-confirmed"
                            for code in results if code != "ok"), results)
        self.assertEqual(self.s.get_shuttle("BUS-RACE")["confirmed_asset_ids"], ["W1"])


class CirculationHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "http_circ.db"
        self.service = LabService(str(self.db_path))
        self.server = create_server(self.service, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_circulation_queries_and_actions(self):
        status, _ = self.request("POST", "/api/classes", {"class_id": "C1", "name": "一班"})
        self.assertEqual(status, 201)
        self.request("POST", "/api/projects", {
            "class_id": "C1", "project_id": "P1", "code": "P1", "name": "课题",
            "min_mass_g": "100", "max_mass_g": "100",
        })
        self.request("POST", "/api/assets", {"asset_id": "W1"})
        self.request("POST", "/api/measurements", {
            "measurement_no": "M1", "kind": "individual", "asset_id": "W1",
            "lower_g": "100", "upper_g": "100",
        })
        status, combo = self.request("POST", "/api/combinations", {
            "class_id": "C1", "project_id": "P1", "asset_ids": ["W1"],
            "combination_id": "SET1", "code": "SET1",
        })
        self.assertEqual(status, 201, combo)

        status, camp = self.request("POST", "/api/campuses", {"campus_id": "CA", "name": "甲"})
        self.assertEqual(status, 201, camp)
        status, camp2 = self.request("POST", "/api/campuses", {"campus_id": "CB", "name": "乙"})
        self.assertEqual(status, 201, camp2)

        status, reg = self.request("POST", "/api/circulation/register",
                                    {"campus_id": "CA", "asset_ids": ["W1"]})
        self.assertEqual(status, 201, reg)
        self.assertEqual(reg["registered_asset_ids"], ["W1"])

        status, bus = self.request("POST", "/api/shuttles", {
            "shuttle_id": "B1", "origin_campus_id": "CA", "destination_campus_id": "CB",
            "depart_minute": 5, "arrive_minute": 10, "capacity": 2,
        })
        self.assertEqual(status, 201, bus)

        status, res = self.request("POST", "/api/reservations", {
            "reservation_id": "R1", "combination_id": "SET1", "campus_id": "CB",
            "start_minute": 20, "end_minute": 30,
        })
        self.assertEqual(status, 201, res)
        self.assertEqual(res["status"], "confirmed")

        status, clock = self.request("GET", "/api/clock")
        self.assertEqual(status, 200)
        self.assertEqual(clock["minute"], 0)

        status, out = self.request("POST", "/api/clock/advance", {"to_minute": 5})
        self.assertEqual(status, 200, out)
        status, loaded = self.request("POST", "/api/shuttles/B1/confirm-loading", {})
        self.assertEqual(status, 200, loaded)
        self.assertEqual(loaded["confirmed_asset_ids"], ["W1"])

        status, shuttles = self.request("GET", "/api/shuttles")
        self.assertEqual(status, 200)
        self.assertEqual(shuttles[0]["confirmed_loads"][0]["asset_id"], "W1")

        status, loc = self.request("GET", "/api/assets/W1/location")
        self.assertEqual(status, 200)
        self.assertEqual(loc["location"]["kind"], "in_transit")
        self.assertEqual(loc["location"]["shuttle_id"], "B1")

        status, overview = self.request("GET", "/api/circulation/overview")
        self.assertEqual(status, 200)
        self.assertIn("reservations", overview)
        self.assertEqual(overview["clock"]["minute"], 5)

        status, out = self.request("POST", "/api/clock/advance", {"to_minute": 10})
        self.assertEqual(status, 200, out)
        status, signed = self.request("POST", "/api/shuttles/B1/sign", {})
        self.assertEqual(status, 200, signed)

        status, out = self.request("POST", "/api/clock/advance", {"to_minute": 20})
        self.assertEqual(status, 200, out)
        status, picked = self.request("POST", "/api/reservations/R1/pickup", {})
        self.assertEqual(status, 200, picked)
        self.assertEqual(picked["status"], "picked_up")

        status, out = self.request("POST", "/api/clock/advance", {"to_minute": 30})
        self.assertEqual(status, 200, out)
        status, returned = self.request("POST", "/api/reservations/R1/return", {})
        self.assertEqual(status, 200, returned)
        self.assertEqual(returned["status"], "completed")

        status, listed = self.request("GET", "/api/reservations?status=completed")
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in listed], ["R1"])

        # Error shape on an unknown route.
        status, missing = self.request("GET", "/api/circulation/nope")
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"]["code"], "not_found")


if __name__ == "__main__":
    unittest.main()
