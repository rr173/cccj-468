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


# POST action endpoints that mutate an existing resource and return 200
# (creating endpoints return 201).
_ACTION_POST_SUFFIXES = (
    "/confirm-loading",
    "/load",
    "/confirm",
    "/confirm-claim",
    "/claim",
    "/withdraw",
    "/sign",
    "/sign-receipt",
    "/receive",
    "/cancel",
    "/pickup",
    "/checkout",
    "/return",
    "/checkin",
    "/quota",
    "/adjust-quota",
)
_ACTION_POST_PATHS = {
    "/api/returns", "/api/clock", "/api/clock/advance", "/api/clock/tick",
    "/api/reevaluate-all", "/api/circulation/replan",
}


def _is_action_post(path: str) -> bool:
    return path in _ACTION_POST_PATHS or path.endswith(_ACTION_POST_SUFFIXES)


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
                if method == "GET" or _is_action_post(path):
                    status = 200
                else:
                    status = 201
                self._send_json(status, payload)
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
                    "/api/clock", "/api/campuses", "/api/circulation/assets",
                    "/api/circulation/locations", "/api/circulation/overview",
                    "/api/shuttles", "/api/reservations",
                    "/api/guarantee-accounts", "/api/guarantee-allocations",
                    "/api/guarantee/overview",
                    "/api/loss-cases", "/api/loss-items", "/api/loss/matching",
                    "/api/loss/overview", "/api/found-reports",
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
            return s.list_assets_detailed()
        if path.startswith("/api/assets/"):
            parts = path.split("/")
            if len(parts) == 4:
                return s.get_asset(parts[3])
            if len(parts) == 5 and parts[4] == "location":
                return s.asset_location(parts[3])

        if path == "/api/clock":
            return s.get_clock()
        if path == "/api/campuses":
            return s.list_campuses()
        if path.startswith("/api/campuses/") and len(path.split("/")) == 4:
            return s.get_campus(path.split("/")[3])

        if path == "/api/circulation/assets":
            return s.list_circulation_assets(
                campus_id=query.get("campus_id", [None])[0]
            )
        if path in ("/api/circulation/locations", "/api/locations"):
            return s.list_asset_locations()
        if path == "/api/circulation/overview":
            return s.circulation_overview()

        if path in ("/api/shuttles", "/api/transfers"):
            return s.list_shuttles(
                campus_id=query.get("campus_id", [None])[0],
                origin_campus_id=query.get("origin_campus_id", [None])[0],
                destination_campus_id=query.get("destination_campus_id", [None])[0],
            )
        if path.startswith("/api/shuttles/") and len(path.split("/")) == 4:
            return s.get_shuttle(path.split("/")[3])

        if path == "/api/reservations":
            selected_raw = query.get("selected", [None])[0]
            selected = None
            if selected_raw is not None:
                selected = _bool_query(query, "selected", True) if selected_raw != "" else True
            return s.list_reservations(
                status=query.get("status", [None])[0],
                combination_id=query.get("combination_id", [None])[0],
                campus_id=query.get("campus_id", [None])[0],
                class_id=query.get("class_id", [None])[0],
                selected=selected,
            )
        if path.startswith("/api/reservations/") and len(path.split("/")) == 4:
            return s.get_reservation(path.split("/")[3])

        # ------------------------------------------------------- guarantee ledger
        if path in ("/api/guarantee-accounts", "/api/guarantees"):
            return s.list_guarantee_accounts()
        if path.startswith("/api/guarantee-accounts/") and len(path.split("/")) == 4:
            return s.get_guarantee_account(path.split("/")[3])
        if path.startswith("/api/guarantees/"):
            parts = path.split("/")
            # /api/guarantees/{id} -> len 4; /api/guarantees/{id}/quota -> len 5 (GET 404)
            if len(parts) == 4:
                return s.get_guarantee_account(parts[3])
        if path in ("/api/guarantee-allocations", "/api/guarantee/allocations"):
            return s.list_guarantee_allocations(
                account_id=query.get("account_id", [None])[0],
                reservation_id=query.get("reservation_id", [None])[0],
                asset_id=query.get("asset_id", [None])[0],
                phase=query.get("phase", [None])[0],
            )
        if path == "/api/guarantee/overview":
            return s.guarantee_overview()

        # --------------------------------------------------------- loss tracing
        loss_status = query.get("status", [None])[0]
        loss_reservation_id = query.get("reservation_id", [None])[0]
        loss_campus_id = query.get("campus_id", [None])[0]
        loss_class_id = query.get("class_id", [None])[0]
        loss_asset_id = query.get("asset_id", [None])[0]
        if path in ("/api/loss-cases", "/api/loss/cases"):
            return s.list_loss_cases(
                status=loss_status, reservation_id=loss_reservation_id,
                campus_id=loss_campus_id, class_id=loss_class_id,
            )
        if path.startswith("/api/loss-cases/") and len(path.split("/")) == 4:
            return s.get_loss_case(path.split("/")[3])
        if path.startswith("/api/loss/cases/") and len(path.split("/")) == 5:
            return s.get_loss_case(path.split("/")[4])

        if path in ("/api/loss-items", "/api/loss/items"):
            return s.list_loss_items(
                status=loss_status, reservation_id=loss_reservation_id,
                asset_id=loss_asset_id, open_only=_bool_query(query, "open", False),
            )
        if path == "/api/loss/matching":
            return s.loss_matching()
        if path == "/api/loss/overview":
            return s.loss_overview()

        if path in ("/api/found-reports", "/api/loss-reports"):
            return s.list_found_reports(status=loss_status, campus_id=loss_campus_id)
        if path.startswith("/api/found-reports/") and len(path.split("/")) == 4:
            return s.get_found_report(path.split("/")[3])
        if path.startswith("/api/loss-reports/") and len(path.split("/")) == 4:
            return s.get_found_report(path.split("/")[3])

        if path == "/api/audit-events":
            return s.list_audit_events(int(query.get("limit", ["100"])[0]))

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

        # ------------------------------------------------ cross-campus circulation
        if path in ("/api/clock", "/api/clock/advance", "/api/clock/tick"):
            return s.advance_clock(data)
        if path == "/api/campuses":
            return s.create_campus(
                campus_id=data.get("campus_id") or data.get("id"),
                name=data.get("name"),
            )
        if path == "/api/circulation/register":
            return s.register_circulation(data)
        if path == "/api/shuttles":
            return s.create_shuttle(data)
        if path.startswith("/api/shuttles/"):
            parts = path.split("/")
            if len(parts) == 5 and parts[4] in ("confirm-loading", "load", "confirm"):
                return s.confirm_shuttle_loading(parts[3], data)
            if len(parts) == 5 and parts[4] in ("sign", "sign-receipt", "receive"):
                return s.sign_shuttle_receipt(parts[3], data)
        if path == "/api/reservations":
            return s.create_reservation(data)
        if path.startswith("/api/reservations/"):
            parts = path.split("/")
            if len(parts) == 5 and parts[4] == "cancel":
                return s.cancel_reservation(parts[3], data)
            if len(parts) == 5 and parts[4] in ("pickup", "checkout"):
                return s.pickup_reservation(parts[3], data)
            if len(parts) == 5 and parts[4] in ("return", "checkin"):
                return s.return_reservation(parts[3], data)
        if path == "/api/circulation/replan":
            return s.replan_circulation(reason=data.get("reason") or "http-manual-replan")

        # ------------------------------------------------------- guarantee accounts
        if path in ("/api/guarantee-accounts", "/api/guarantees"):
            return s.create_guarantee_account(data)
        if path.startswith("/api/guarantee-accounts/"):
            parts = path.split("/")
            if len(parts) == 5 and parts[4] in ("quota", "adjust-quota", "adjust"):
                return s.adjust_guarantee_quota(parts[3], data)
            if len(parts) == 4:
                # POST to the account resource itself acts as a quota adjust
                # for convenience when the body carries {"quota": N}.
                return s.adjust_guarantee_quota(parts[3], data)
        if path.startswith("/api/guarantees/"):
            parts = path.split("/")
            if len(parts) == 5 and parts[4] in ("quota", "adjust-quota", "adjust"):
                return s.adjust_guarantee_quota(parts[3], data)
            if len(parts) == 4:
                return s.adjust_guarantee_quota(parts[3], data)

        # --------------------------------------------------------- loss tracing
        if path in ("/api/loss-cases", "/api/loss/register"):
            return s.register_loss_case(data)
        if path in ("/api/found-reports", "/api/loss-reports"):
            return s.register_found_report(data)
        for report_prefix in ("/api/found-reports/", "/api/loss-reports/"):
            if path.startswith(report_prefix):
                parts = path.split("/")
                if len(parts) == 5 and parts[4] in ("withdraw", "cancel"):
                    return s.withdraw_found_report(parts[3], data)
                if len(parts) == 5 and parts[4] in ("confirm-claim", "claim", "confirm"):
                    return s.confirm_found_claim(parts[3], data)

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
