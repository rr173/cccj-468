import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from threading import Thread

from weight_lab.api import create_server
from weight_lab.service import LabService


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "api.db"
        self.service = LabService(str(self.db_path))
        self.server = create_server(self.service, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_health_crud_issue_return_and_error_shape(self):
        status, health = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])

        status, clazz = self.request("POST", "/api/classes", {"class_id": "C1", "name": "一班"})
        self.assertEqual(status, 201, clazz)
        self.assertEqual(clazz["id"], "C1")

        status, project = self.request("POST", "/api/projects", {
            "class_id": "C1", "project_id": "P1", "code": "P1",
            "name": "量程课题", "min_mass_g": "100", "max_mass_g": "100",
        })
        self.assertEqual(status, 201, project)

        status, asset = self.request("POST", "/api/assets", {
            "asset_id": "W-1", "label": "100g", "nominal_mass_g": "100",
        })
        self.assertEqual(status, 201, asset)

        status, measurement = self.request("POST", "/api/measurements", {
            "measurement_no": "M1", "kind": "individual", "asset_id": "W-1",
            "lower_g": "100", "upper_g": "100",
        })
        self.assertEqual(status, 201, measurement)
        self.assertEqual(measurement["version"], 1)

        status, combo = self.request("POST", "/api/combinations", {
            "class_id": "C1", "project_id": "P1", "asset_ids": ["W-1"],
            "combination_id": "SET1", "code": "SET1",
        })
        self.assertEqual(status, 201, combo)
        self.assertTrue(combo["continuable"])
        self.assertEqual(combo["latest_evaluation"]["min_total_g"], "100")

        status, states = self.request("GET", "/api/states?class_id=C1")
        self.assertEqual(status, 200)
        self.assertEqual([state["id"] for state in states], ["SET1"])

        status, issue = self.request("POST", "/api/issues", {
            "class_id": "C1", "asset_ids": ["W-1"], "occurred_at": "2026-12-06T09:00:00Z",
        })
        self.assertEqual(status, 201, issue)
        self.assertEqual(issue["lines"][0]["asset_id"], "W-1")

        status, inventory = self.request("GET", "/api/assets")
        self.assertEqual(status, 200)
        self.assertEqual(inventory[0]["holder_class_id"], "C1")

        status, returned = self.request("POST", "/api/returns", {
            "class_id": "C1", "asset_ids": ["W-1"], "occurred_at": "2026-12-06T10:00:00Z",
        })
        self.assertEqual(status, 200, returned)
        self.assertEqual(returned["items"][0]["asset_id"], "W-1")

        status, suggestions = self.request("POST", "/api/suggestions", {
            "class_id": "C1", "project_id": "P1", "max_assets": 2, "limit": 5,
        })
        self.assertIn(status, (200, 201), suggestions)
        self.assertEqual(suggestions["suggestions"][0]["asset_ids"], ["W-1"])

        status, missing = self.request("GET", "/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"]["code"], "not_found")

    def test_http_rejects_unreachable_range_with_conflict_or_range_details(self):
        self.request("POST", "/api/classes", {"class_id": "C1", "name": "一班"})
        self.request("POST", "/api/projects", {
            "class_id": "C1", "project_id": "P1", "code": "P1",
            "name": "课题", "min_mass_g": "0", "max_mass_g": "10",
        })
        self.request("POST", "/api/assets", {"asset_id": "W-1"})
        self.request("POST", "/api/measurements", {
            "measurement_no": "M1", "kind": "individual", "asset_id": "W-1",
            "lower_g": "100", "upper_g": "101",
        })
        status, payload = self.request("POST", "/api/combinations", {
            "class_id": "C1", "project_id": "P1", "asset_ids": ["W-1"],
        })
        self.assertEqual(status, 422)
        self.assertEqual(payload["error"]["code"], "total-above-project-maximum")
        self.assertEqual(payload["error"]["details"]["max_total_g"], "101")


if __name__ == "__main__":
    unittest.main()
