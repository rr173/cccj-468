import tempfile
import unittest
from pathlib import Path

from weight_lab.service import LabService, ServiceError


class ServiceWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "lab.db"
        self.service = LabService(str(self.db_path))

    def tearDown(self):
        self.temp.cleanup()

    def add_asset(self, asset_id="W-01", due="2027-01-01"):
        self.service.register_asset(asset_id, label=asset_id, nominal_mass_g="100",
                                   calibration_due_date=due)

    def add_individual(self, no, asset_id, low, high):
        return self.service.register_measurement({
            "measurement_no": no,
            "kind": "individual",
            "asset_id": asset_id,
            "lower_g": low,
            "upper_g": high,
        })

    def test_individual_bounds_insufficient_then_joint_measurement_releases(self):
        self.service.create_class("A", "一班")
        self.service.create_project("A", "课题", "298", "302",
                                    project_id="P1", code="P1")
        for aid in ("W-01", "W-02", "W-03"):
            self.add_asset(aid)
            self.add_individual(f"M-{aid}", aid, "99", "101")

        with self.assertRaises(ServiceError) as caught:
            self.service.create_combination("A", "P1", ["W-01", "W-02", "W-03"],
                                             combination_id="SET-TRY")
        error = caught.exception
        self.assertEqual(error.status, 422)
        self.assertEqual(error.code, "total-below-project-minimum")
        self.assertEqual(error.details["min_total_g"], "297")
        self.assertEqual(error.details["max_total_g"], "303")
        self.assertEqual(self.service.list_combinations(), [])

        self.service.register_measurement({
            "measurement_no": "M-SUM", "kind": "sum",
            "asset_a_id": "W-01", "asset_b_id": "W-02",
            "lower_g": "199", "upper_g": "201",
        })
        self.service.register_measurement({
            "measurement_no": "M-DIFF", "kind": "difference",
            "asset_a_id": "W-02", "asset_b_id": "W-03",
            "lower_g": "-0.5", "upper_g": "0.5",
        })
        combo = self.service.create_combination(
            "A", "P1", ["W-01", "W-02", "W-03"], combination_id="SET-1"
        )
        self.assertTrue(combo["continuable"])
        self.assertEqual(combo["latest_evaluation"]["min_total_g"], "298")
        self.assertEqual(combo["latest_evaluation"]["max_total_g"], "302")
        self.assertEqual(len(combo["basis"]["measurements"]), 5)

    def test_duplicate_asset_in_one_state_is_rejected(self):
        self.service.create_class("A", "一班")
        self.service.create_project("A", "课题", "0", "1000",
                                    project_id="P1", code="P1")
        self.add_asset()
        self.add_individual("M1", "W-01", "100", "100")
        with self.assertRaises(ServiceError) as caught:
            self.service.create_combination("A", "P1", ["W-01", "W-01"])
        self.assertEqual(caught.exception.status, 400)

    def test_conflicting_measurements_report_sources_and_issue_nothing(self):
        self.service.create_class("X", "冲突班")
        self.service.create_project("X", "宽课题", "0", "1000",
                                    project_id="PX", code="PX")
        self.add_asset("W-X")
        self.add_individual("M-A", "W-X", "100", "101")
        self.add_individual("M-B", "W-X", "102", "103")

        with self.assertRaises(ServiceError) as caught:
            self.service.create_combination("X", "PX", ["W-X"], combination_id="SET-X")
        error = caught.exception
        self.assertEqual(error.status, 422)
        self.assertEqual(error.code, "measurement-conflict")
        self.assertEqual(set(error.details["conflicting_measurement_ids"]), {"1", "2"})
        self.assertEqual(self.service.list_combinations(), [])

    def test_inventory_exclusivity_rotation_and_reconfiguration_pool(self):
        self.service.create_class("A", "一班")
        self.service.create_class("B", "二班")
        self.service.create_project("A", "PA", "0", "1000", project_id="PA", code="PA")
        self.service.create_project("B", "PB", "0", "1000", project_id="PB", code="PB")
        for aid in ("W-01", "W-02"):
            self.add_asset(aid)
            self.add_individual(f"M-{aid}", aid, "100", "100")

        issue_a = self.service.register_issue({
            "class_id": "A", "asset_ids": ["W-01", "W-02"],
            "occurred_at": "2026-12-06T09:00:00Z",
        })
        self.assertEqual(len(issue_a["lines"]), 2)

        with self.assertRaises(ServiceError) as caught:
            self.service.register_issue({"class_id": "B", "asset_ids": ["W-01"]})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "asset-already-issued")

        pool_b = {item["asset_id"]: item["pool_status"]
                  for item in self.service.reconfigurable_pool("B")}
        self.assertEqual(pool_b["W-01"], "held_by_other")
        self.assertEqual(pool_b["W-02"], "held_by_other")

        # Class A can rotate both held entities across multiple states.
        combo_a1 = self.service.create_combination(
            "A", "PA", ["W-01"], combination_id="A1"
        )
        combo_a2 = self.service.create_combination(
            "A", "PA", ["W-02"], combination_id="A2"
        )
        self.assertTrue(combo_a1["can_execute_now"])
        self.assertTrue(combo_a2["can_execute_now"])

        # Return W-01; it becomes genuinely available and B can take it.
        returned = self.service.register_return({
            "class_id": "A", "asset_ids": ["W-01"],
            "occurred_at": "2026-12-06T10:00:00Z",
        })
        self.assertEqual(len(returned["items"]), 1)
        issue_b = self.service.register_issue({
            "class_id": "B", "asset_ids": ["W-01"],
            "occurred_at": "2026-12-06T10:05:00Z",
        })
        self.assertEqual(issue_b["lines"][0]["asset_id"], "W-01")

        pool_a = {item["asset_id"]: item["pool_status"]
                  for item in self.service.reconfigurable_pool("A")}
        self.assertEqual(pool_a["W-01"], "held_by_other")
        self.assertEqual(pool_a["W-02"], "held_by_class")

        with self.assertRaises(ServiceError) as caught:
            self.service.create_combination("A", "PA", ["W-01"], combination_id="A3")
        self.assertEqual(caught.exception.code, "assets-held-by-other-class")

    def test_suggestions_search_current_pool_and_respect_holders(self):
        self.service.create_class("A", "一班")
        self.service.create_class("B", "二班")
        self.service.create_project("A", "精确 100g", "100", "100",
                                    project_id="PA", code="PA")
        self.add_asset("W-01")
        self.add_asset("W-02")
        self.add_individual("M-W01", "W-01", "100", "100")
        self.add_individual("M-W02", "W-02", "50", "50")

        result = self.service.suggest_combinations({
            "class_id": "A", "project_id": "PA", "max_assets": 2, "limit": 10,
        })
        self.assertEqual(result["returned"], 1)
        self.assertEqual(result["suggestions"][0]["asset_ids"], ["W-01"])
        self.assertEqual(result["suggestions"][0]["min_total_g"], "100")

        # W-01 is physically taken by Class B; Class A's suggestion pool loses it.
        self.service.register_issue({"class_id": "B", "asset_ids": ["W-01"]})
        result = self.service.suggest_combinations({
            "class_id": "A", "project_id": "PA", "max_assets": 2,
        })
        self.assertEqual(result["suggestions"], [])

        with self.assertRaises(ServiceError) as caught:
            self.service.suggest_combinations({
                "class_id": "A", "project_id": "PA", "asset_ids": ["W-01"],
            })
        self.assertEqual(caught.exception.code, "candidate-not-reconfigurable")

    def test_version_replacement_history_and_calibration_suspension_recovery(self):
        self.service.create_class("A", "一班")
        self.service.create_project("A", "精确课题", "100", "100",
                                    project_id="P1", code="P1")
        self.add_asset("W-01", due="2026-12-05")
        self.add_individual("M-W01", "W-01", "100", "100")
        combo = self.service.create_combination("A", "P1", ["W-01"], combination_id="SET1")
        self.assertTrue(combo["continuable"])
        original_measurement_id = combo["basis"]["measurements"][0]["id"]

        # A new same-number version changes the evidence and suspends the state.
        self.service.register_measurement({
            "measurement_no": "M-W01", "kind": "individual", "asset_id": "W-01",
            "lower_g": "102", "upper_g": "103",
        })
        combo = self.service.get_combination("SET1")
        self.assertEqual(combo["status"], "suspended")
        self.assertEqual(combo["suspension_reason"], "total-above-project-maximum")

        # A third version restores the exact project interval.
        self.service.register_measurement({
            "measurement_no": "M-W01", "kind": "individual", "asset_id": "W-01",
            "lower_g": "100", "upper_g": "100",
        })
        combo = self.service.get_combination("SET1")
        self.assertEqual(combo["status"], "issued")

        history = self.service.measurement_history("M-W01")
        self.assertEqual([m["version"] for m in history], [3, 2, 1])
        v1 = next(m for m in history if m["version"] == 1)
        v2 = next(m for m in history if m["version"] == 2)
        v3 = history[0]
        self.assertEqual(v1["superseded_by_id"], v2["id"])
        self.assertEqual(v2["superseded_by_id"], v3["id"])
        self.assertFalse(v1["is_current"])
        self.assertFalse(v2["is_current"])
        self.assertTrue(v3["is_current"])

        # Calibration expiry deactivates current evidence and suspends again.
        event = self.service.record_calibration_event({
            "asset_id": "W-01", "event_type": "expired",
            "occurred_at": "2026-12-06T10:00:00Z", "due_date": "2026-12-05",
        })
        result = next(x for x in event["reevaluated_states"] if x["combination_id"] == "SET1")
        self.assertEqual(result["status"], "suspended")

        # Original issuance basis is immutable and still points to v1.
        stored = self.service.get_combination("SET1")
        self.assertEqual(stored["basis"]["measurements"][0]["id"], original_measurement_id)
        self.assertEqual(stored["basis"]["measurements"][0]["version"], 1)

        # Recalibration with a new same-number measurement restores continuity.
        event = self.service.record_calibration_event({
            "asset_id": "W-01", "event_type": "recalibrated",
            "occurred_at": "2026-12-06T11:00:00Z", "due_date": "2027-12-06",
            "measurement": {
                "measurement_no": "M-W01", "kind": "individual", "asset_id": "W-01",
                "lower_g": "100", "upper_g": "100",
            },
        })
        result = next(x for x in event["reevaluated_states"] if x["combination_id"] == "SET1")
        self.assertEqual(result["status"], "issued")
        self.assertEqual(self.service.get_asset("W-01")["calibration_state"], "valid")
        evaluations = self.service.list_state_evaluations("SET1")
        self.assertGreaterEqual(len(evaluations), 4)


if __name__ == "__main__":
    unittest.main()
