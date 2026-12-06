"""Stdlib HTTP JSON API for the shared weight laboratory."""

from __future__ import annotations

import json
import sqlite3
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .evaluation import utc_now
from .service import LabService, ServiceError


def _bool_query(query: dict[str, list[str]], name: str, default: bool = False) -> bool:
    value = query.get(name, [None])[0]
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


class ApiHandler(BaseHTTPRequestHandler):
    service: LabService | None = None

    server_version = "WeightLab/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        # Keep test/demo output readable; errors are still printed by handlers.
        return

    # ------------------------------------------------------------- responses

    def _send_json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, error: ServiceError) -> None:
        self._send_json(
            error.status,
            {
                "error": {
                    "code": error.code,
                    "message": error.message,
                    "details": error.details,
                }
            },
        )

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError as exc:
            raise ServiceError("Content-Length 无效", status=400, code="bad_request") from exc
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceError(f"请求体不是合法 JSON: {exc}", status=400, code="invalid_json") from exc
        if not isinstance(data, dict):
            raise ServiceError("JSON 请求体必须是对象", status=400, code="invalid_json")
        return data

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    # ------------------------------------------------------------------ GET

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def _handle(self, method: str) -> None:
        assert self.service is not None
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            if method == "GET":
                payload = self._route_get(path, query)
            else:
                data = self._read_json()
                payload = self._route_post(path, data)
            if payload is not None:
                self._send_json(200 if method == "GET" or path in ("/api/returns",) else 201, payload)
        except ServiceError as exc:
            self._send_error(exc)
        except (ValueError, TypeError) as exc:
            self._send_json(400, {"error": {"code": "bad_request", "message": str(exc), "details": {}}})
        except sqlite3.IntegrityError as exc:
            self._send_json(409, {"error": {"code": "integrity_conflict", "message": str(exc), "details": {}}})
        except Exception as exc:  # pragma: no cover - defensive API boundary
            traceback.print_exc()
            self._send_json(
                500,
                {"error": {"code": "internal_error", "message": f"服务器内部错误: {exc}", "details": {}}},
            )

    def _route_get(self, path: str, query: dict[str, list[str]]) -> object | None:
        s = self.service
        assert s is not None

        if path == "/":
            return {
                "service": "weight-lab",
                "version": "1.0.0",
                "time": utc_now(),
                "endpoints": [
                    "/api/health", "/api/classes", "/api/projects", "/api/assets",
                    "/api/measurements", "/api/combinations", "/api/states",
                    "/api/evaluate", "/api/suggestions",
                    "/api/issues", "/api/returns", "/api/calibration-events", "/api/audit-events",
                ],
            }
        if path == "/api/health":
            return {"ok": True, "service": "weight-lab", "time": utc_now(), "db": s.db.path}

        if path == "/api/classes":
            return s.list_classes()
        if path.startswith("/api/classes/"):
            parts = path.split("/")
            if len(parts) == 4:
                return s.get_class(parts[3])
            if len(parts) == 5 and parts[4] == "available-assets":
                return s.reconfigurable_pool(parts[3])
            if len(parts) == 5 and parts[4] == "states":
                return s.list_current_states(
                    parts[3],
                    continuable=_bool_query(query, "continuable", True),
                    require_physical=_bool_query(query, "physical", False),
                )

        if path == "/api/projects":
            return s.list_projects(query.get("class_id", [None])[0])
        if path.startswith("/api/projects/") and len(path.split("/")) == 4:
            return s.get_project(path.split("/")[3])

        if path == "/api/assets":
            return s.list_assets()
        if path.startswith("/api/assets/") and len(path.split("/")) == 4:
            return s.get_asset(path.split("/")[3])

        if path == "/api/measurements":
            return s.list_measurements(
                query.get("measurement_no", [None])[0],
                current_only=_bool_query(query, "current", False),
            )
        if path.startswith("/api/measurements/") and len(path.split("/")) == 4:
            measurement_id = path.split("/")[3]
            if not measurement_id.isdigit():
                raise ServiceError("测量 ID 必须是整数", status=400, code="bad_request")
            return s.get_measurement(int(measurement_id))
        if path.startswith("/api/measurement-nos/") and path.endswith("/history"):
            number = path.split("/")[3]
            return s.measurement_history(number)

        if path == "/api/combinations":
            return s.list_combinations(
                class_id=query.get("class_id", [None])[0],
                status=query.get("status", [None])[0],
                continuable=(
                    None
                    if "continuable" not in query
                    else _bool_query(query, "continuable", True)
                ),
            )
        if path.startswith("/api/combinations/"):
            parts = path.split("/")
            if len(parts) == 4:
                return s.get_combination(parts[3])
            if len(parts) == 5 and parts[4] == "evaluations":
                return s.list_state_evaluations(parts[3])

        if path == "/api/states":
            return s.list_current_states(
                class_id=query.get("class_id", [None])[0],
                continuable=_bool_query(query, "continuable", True),
                require_physical=_bool_query(query, "physical", False),
            )

        if path == "/api/issues":
            return s.list_issue_batches(
                class_id=query.get("class_id", [None])[0],
                active_only=_bool_query(query, "active", False),
            )
        if path.startswith("/api/issues/") and len(path.split("/")) == 4:
            return s.get_issue_batch(path.split("/")[3])

        if path == "/api/returns":
            return s.list_return_batches(query.get("class_id", [None])[0])
        if path.startswith("/api/returns/") and len(path.split("/")) == 4:
            return s.get_return_batch(path.split("/")[3])

        if path == "/api/calibration-events":
            return s.list_calibration_events(query.get("asset_id", [None])[0])
        if path == "/api/audit-events":
            return s.list_audit_events(int(query.get("limit", ["100"])[0]))

        raise ServiceError(f"未知 GET 路由: {path}", status=404, code="not_found")

    # ---------------------------------------------------------------- POST

    def _route_post(self, path: str, data: dict) -> object | None:
        s = self.service
        assert s is not None

        if path == "/api/classes":
            return s.create_class(
                class_id=data.get("class_id"), name=data.get("name")
            )
        if path == "/api/projects":
            return s.create_project(
                class_id=data.get("class_id"),
                name=data.get("name"),
                min_mass_g=data.get("min_mass_g"),
                max_mass_g=data.get("max_mass_g"),
                project_id=data.get("project_id"),
                code=data.get("code"),
                description=data.get("description"),
            )
        if path == "/api/assets":
            return s.register_asset(
                asset_id=data.get("asset_id"),
                label=data.get("label"),
                nominal_mass_g=data.get("nominal_mass_g"),
                calibration_due_date=data.get("calibration_due_date"),
            )
        if path == "/api/measurements":
            return s.register_measurement(data)
        if path == "/api/calibration-events":
            return s.record_calibration_event(data)
        if path == "/api/combinations":
            return s.create_combination(
                class_id=data.get("class_id"),
                project_id=data.get("project_id"),
                asset_ids=data.get("asset_ids") or [],
                combination_id=data.get("combination_id"),
                code=data.get("code"),
                note=data.get("note"),
            )
        if path.startswith("/api/combinations/") and path.endswith("/reevaluate"):
            cid = path.split("/")[3]
            return s.reevaluate_combination(cid)
        if path == "/api/evaluate":
            return s.evaluate_request(data)
        if path == "/api/suggestions":
            return s.suggest_combinations(data)
        if path == "/api/issues":
            return s.register_issue(data)
        if path == "/api/returns":
            return s.register_return(data)
        if path == "/api/reevaluate-all":
            return s.reevaluate_all(trigger=data.get("trigger") or "http-manual")

        raise ServiceError(f"未知 POST 路由: {path}", status=404, code="not_found")


def create_server(service: LabService, host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    handler = type("BoundApiHandler", (ApiHandler,), {"service": service})
    server = ThreadingHTTPServer((host, port), handler)
    return server


def serve(database: str, host: str = "127.0.0.1", port: int = 8000) -> None:
    service = LabService(database)
    server = create_server(service, host, port)
    print(f"Weight Lab API listening on http://{host}:{port} (db={database})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
