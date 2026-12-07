"""Cross-campus shuttle borrowing for the shared weight laboratory.

This mixin extends :class:`LabService` with:

* integer-minute keeper clock;
* campuses and one-time circulation registration;
* scheduled shuttles with capacity, once-only loading confirmation and
  whole-vehicle receipt;
* cross-campus reservations bound to issued, still-qualified combinations;
* whole-set pickup / return facts;
* the order-preserving greedy replanner that protects earlier commitments and
  marks unselected orders as ``waiting`` (待调剂).

Every state change is persisted in SQLite and the loading arrangement is
rebuilt inside the same write transaction, so restarting the process resumes
exactly where it stopped and concurrent requests linearize on the
``BEGIN IMMEDIATE`` write lock.
"""

from __future__ import annotations

import uuid
from typing import Any, Sequence

from .errors import ConflictError, NotFoundError, ServiceError
from .evaluation import utc_now
from .guarantee import solve_guarantee_allocation
from .planner import (
    InitialState,
    ShuttleInfo,
    UsageTask,
    solve_plan,
)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


def _json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _minute(value: Any, field: str, *, allow_negative: bool = False) -> int:
    if isinstance(value, bool):
        raise ServiceError(f"{field} 必须是整数分钟", status=400, code="bad_request")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        result = int(value.strip())
    else:
        raise ServiceError(f"{field} 必须是整数分钟", status=400, code="bad_request")
    if not allow_negative and result < 0:
        raise ServiceError(f"{field} 不能为负数", status=400, code="bad_request")
    return result


class CirculationMixin:
    # ---------------------------------------------------------------- clock

    def ensure_clock(self) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO clock_state (id, current_minute, updated_at) VALUES (1, 0, ?)",
                (utc_now(),),
            )

    def _clock_minute(self, conn: Any) -> int:
        row = conn.execute("SELECT current_minute FROM clock_state WHERE id=1").fetchone()
        if row is None:  # pragma: no cover - ensure_clock runs at construction
            return 0
        return int(row["current_minute"])

    def get_clock(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            minute = self._clock_minute(conn)
            row = conn.execute("SELECT * FROM clock_state WHERE id=1").fetchone()
        return {"minute": minute, "updated_at": row["updated_at"] if row else utc_now()}

    def advance_clock(self, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        with self.db.transaction() as conn:
            current = self._clock_minute(conn)
            if "minutes" in data and data["minutes"] is not None:
                delta = _minute(data["minutes"], "minutes", allow_negative=True)
                if delta < 0:
                    raise ServiceError("时钟只能向前推进，minutes 不能为负",
                                       status=400, code="clock-movement-backwards")
                target = current + delta
            elif any(key in data for key in ("to_minute", "minute", "current_minute")):
                raw = data.get("to_minute", data.get("minute", data.get("current_minute")))
                target = _minute(raw, "to_minute")
                if target < current:
                    raise ServiceError(
                        f"时钟只能向前推进：目标分钟 {target} 早于当前 {current}",
                        status=400, code="clock-movement-backwards",
                        details={"current_minute": current, "target_minute": target},
                    )
            else:
                raise ServiceError("需要 minutes（增量）或 to_minute（目标分钟）",
                                   status=400, code="bad_request")
            conn.execute(
                "UPDATE clock_state SET current_minute=?, updated_at=? WHERE id=1",
                (target, utc_now()),
            )
            summary = self._replan(conn, reason=f"clock-advance:{current}->{target}")
            self._audit(conn, "clock-advanced", "clock", "1",
                        {"from_minute": current, "to_minute": target})
        return {"clock": {"minute": target, "updated_at": utc_now()}, "replan": summary}

    # -------------------------------------------------------------- campuses

    def create_campus(self, campus_id: str | None = None, name: str | None = None,
                      *, campus_id_alt: str | None = None) -> dict[str, Any]:
        cid = campus_id or campus_id_alt or _new_id("CAMP")
        cid = str(cid).strip()
        if not name or not str(name).strip():
            raise ServiceError("校区名称不能为空", status=400, code="bad_request")
        now = utc_now()
        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM campuses WHERE id=?", (cid,)).fetchone():
                raise ConflictError(f"校区编号已存在: {cid}", code="campus-exists")
            conn.execute("INSERT INTO campuses (id, name, created_at) VALUES (?, ?, ?)",
                         (cid, str(name).strip(), now))
            self._audit(conn, "campus-created", "campus", cid, {"name": name})
        return self.get_campus(cid)

    def list_campuses(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM circulation_assets ca WHERE ca.start_campus_id=c.id) AS registered_asset_count,
                       (SELECT COUNT(*) FROM shuttles s WHERE s.origin_campus_id=c.id) AS outbound_shuttle_count,
                       (SELECT COUNT(*) FROM shuttles s WHERE s.destination_campus_id=c.id) AS inbound_shuttle_count
                  FROM campuses c ORDER BY c.created_at, c.id
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def get_campus(self, campus_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM campuses WHERE id=?", (str(campus_id),)).fetchone()
        if not row:
            raise NotFoundError("校区", campus_id)
        return dict(row)

    # ------------------------------------------------- circulation registration

    def assert_assets_not_circulating(
        self, conn: Any, asset_ids: Sequence[str], *, entrypoint: str
    ) -> None:
        if not asset_ids:
            return
        placeholders = ",".join("?" for _ in asset_ids)
        rows = conn.execute(
            f"""
            SELECT ca.asset_id, ca.start_campus_id, c.name AS start_campus_name
              FROM circulation_assets ca JOIN campuses c ON c.id=ca.start_campus_id
             WHERE ca.asset_id IN ({placeholders})
            """,
            [str(a) for a in asset_ids],
        ).fetchall()
        if rows:
            raise ConflictError(
                "下列砝码已参加跨校周转，不能通过原发放/归还入口办理；"
                "请使用跨校预约的装车交接与整组领还流程",
                code="asset-in-cross-circulation",
                details={
                    "entrypoint": entrypoint,
                    "circulating_assets": [dict(row) for row in rows],
                },
            )

    def register_circulation(self, data: dict[str, Any]) -> dict[str, Any]:
        campus_id = data.get("campus_id") or data.get("campus") or data.get("start_campus_id")
        if not campus_id:
            raise ServiceError("campus_id（起始校区）不能为空", status=400, code="bad_request")
        self.get_campus(str(campus_id))
        raw_ids = data.get("asset_ids")
        if raw_ids is None and data.get("asset_id") is not None:
            raw_ids = [data.get("asset_id")]
        if not raw_ids:
            raise ServiceError("asset_ids 至少包含一块砝码", status=400, code="bad_request")
        asset_ids: list[str] = []
        for raw in raw_ids:
            aid = str(raw).strip()
            if aid and aid not in asset_ids:
                asset_ids.append(aid)
        if not asset_ids:
            raise ServiceError("asset_ids 至少包含一块砝码", status=400, code="bad_request")
        note = data.get("note")
        registered: list[str] = []
        already: list[dict[str, Any]] = []
        with self.db.transaction() as conn:
            now_minute = self._clock_minute(conn)
            now = utc_now()
            for aid in asset_ids:
                if not conn.execute("SELECT 1 FROM assets WHERE asset_id=?", (aid,)).fetchone():
                    raise NotFoundError("砝码", aid)
                existing = conn.execute(
                    "SELECT * FROM circulation_assets WHERE asset_id=?", (aid,)
                ).fetchone()
                if existing:
                    if existing["start_campus_id"] != str(campus_id):
                        raise ConflictError(
                            f"砝码 {aid} 已登记起始校区 {existing['start_campus_id']}，"
                            "不能改登为其他起始校区",
                            code="circulation-campus-conflict",
                            details={"asset_id": aid,
                                    "registered_campus_id": existing["start_campus_id"],
                                    "requested_campus_id": str(campus_id)},
                        )
                    already.append({"asset_id": aid, "start_campus_id": existing["start_campus_id"]})
                    continue
                open_issue = conn.execute(
                    """
                    SELECT il.id, il.class_id, c.name AS class_name
                      FROM issue_lines il JOIN classes c ON c.id=il.class_id
                     WHERE il.asset_id=? AND il.returned_at IS NULL
                    """,
                    (aid,),
                ).fetchone()
                if open_issue:
                    raise ConflictError(
                        f"砝码 {aid} 存在未结领用，不能登记跨校周转；请先通过原归还入口结清",
                        code="asset-has-open-issue",
                        details={"asset_id": aid, "open_issue": dict(open_issue)},
                    )
                conn.execute(
                    """
                    INSERT INTO circulation_assets
                        (asset_id, start_campus_id, registered_at_minute, registered_at, note)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (aid, str(campus_id), now_minute, now, note),
                )
                conn.execute(
                    """
                    INSERT INTO asset_location_events
                        (asset_id, minute, kind, campus_id, shuttle_id, reservation_id,
                         detail_json, created_at)
                    VALUES (?, ?, 'registered', ?, NULL, NULL, ?, ?)
                    """,
                    (aid, now_minute, str(campus_id),
                     _json_dumps({"start_campus_id": str(campus_id)}), now),
                )
                registered.append(aid)
            self._audit(
                conn, "circulation-registered", "campus", str(campus_id),
                {"registered": registered, "already_registered": already,
                 "clock_minute": now_minute, "note": note},
            )
            summary = self._replan(conn, reason="circulation-registered")
        return {
            "campus_id": str(campus_id),
            "clock_minute": now_minute,
            "registered_asset_ids": registered,
            "already_registered": already,
            "replan": summary,
            "circulation_assets": self.list_circulation_assets(campus_id=str(campus_id)),
        }

    def list_circulation_assets(self, *, campus_id: str | None = None) -> list[dict[str, Any]]:
        sql = """
            SELECT ca.*, a.label, a.nominal_mass_g, a.calibration_state, c.name AS start_campus_name
              FROM circulation_assets ca
              JOIN assets a ON a.asset_id=ca.asset_id
              JOIN campuses c ON c.id=ca.start_campus_id
        """
        params: list[Any] = []
        if campus_id:
            sql += " WHERE ca.start_campus_id=?"
            params.append(campus_id)
        sql += " ORDER BY ca.registered_at_minute, ca.asset_id"
        with self.db.connect() as conn:
            rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
            now = self._clock_minute(conn)
            for item in rows:
                item["current_location"] = self._location_view(conn, item["asset_id"], now)
        return rows

    # --------------------------------------------------------------- shuttles

    def create_shuttle(self, data: dict[str, Any]) -> dict[str, Any]:
        sid = str(data.get("shuttle_id") or data.get("id") or _new_id("BUS")).strip()
        code = data.get("code") or sid
        origin = data.get("origin_campus_id") or data.get("origin")
        destination = (data.get("destination_campus_id") or data.get("destination")
                       or data.get("to_campus_id"))
        if not origin or not destination:
            raise ServiceError("班车必须指定 origin_campus_id 与 destination_campus_id",
                               status=400, code="bad_request")
        origin = str(origin)
        destination = str(destination)
        self.get_campus(origin)
        self.get_campus(destination)
        if origin == destination:
            raise ServiceError("班车起讫校区必须不同", status=400, code="bad_request")
        depart = _minute(data.get("depart_minute", data.get("depart")), "depart_minute")
        arrive = _minute(data.get("arrive_minute", data.get("arrive")), "arrive_minute")
        capacity_raw = data.get("capacity", data.get("max_assets", data.get("seats")))
        if capacity_raw is None:
            raise ServiceError("班车必须指定 capacity（最多装几件）", status=400, code="bad_request")
        capacity = _minute(capacity_raw, "capacity")
        if capacity < 1:
            raise ServiceError("班车容量至少为 1", status=400, code="bad_request")
        if depart >= arrive:
            raise ServiceError("出发分钟必须早于计划到达分钟", status=400,
                               code="shuttle-time-invalid",
                               details={"depart_minute": depart, "arrive_minute": arrive})
        note = data.get("note")
        now = utc_now()
        with self.db.transaction() as conn:
            current = self._clock_minute(conn)
            if depart < current:
                raise ServiceError(
                    f"出发分钟 {depart} 不得早于班车登记时刻（当前时钟 {current}）",
                    status=400, code="departure-before-registration",
                    details={"depart_minute": depart, "registered_at_minute": current},
                )
            if conn.execute("SELECT 1 FROM shuttles WHERE id=?", (sid,)).fetchone():
                raise ConflictError(f"班车编号已存在: {sid}", code="shuttle-exists")
            if conn.execute("SELECT 1 FROM shuttles WHERE code=?", (str(code),)).fetchone():
                raise ConflictError(f"班车代码已存在: {code}", code="shuttle-code-exists")
            conn.execute(
                """
                INSERT INTO shuttles
                    (id, code, origin_campus_id, destination_campus_id,
                     depart_minute, arrive_minute, capacity,
                     registered_at_minute, registered_at, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sid, str(code), origin, destination, depart, arrive, capacity,
                 current, now, note),
            )
            self._audit(conn, "shuttle-registered", "shuttle", sid, {
                "code": code, "origin": origin, "destination": destination,
                "depart_minute": depart, "arrive_minute": arrive, "capacity": capacity,
                "registered_at_minute": current,
            })
            summary = self._replan(conn, reason=f"shuttle-registered:{sid}")
        result = self.get_shuttle(sid)
        result["replan"] = summary
        return result

    def _serialize_shuttle(self, conn: Any, row: Any, *, now: int | None = None) -> dict[str, Any]:
        shuttle = dict(row)
        now = self._clock_minute(conn) if now is None else now
        origin = conn.execute("SELECT name FROM campuses WHERE id=?",
                              (shuttle["origin_campus_id"],)).fetchone()
        destination = conn.execute("SELECT name FROM campuses WHERE id=?",
                                   (shuttle["destination_campus_id"],)).fetchone()
        shuttle["origin_campus_name"] = origin["name"] if origin else None
        shuttle["destination_campus_name"] = destination["name"] if destination else None

        planned_rows = conn.execute(
            """
            SELECT pl.asset_id, pl.reservation_id, pl.leg_position,
                   pl.depart_minute, pl.arrive_minute, a.label AS asset_label
              FROM plan_legs pl JOIN assets a ON a.asset_id=pl.asset_id
             WHERE pl.shuttle_id=? ORDER BY pl.reservation_id, pl.leg_position, pl.asset_id
            """,
            (shuttle["id"],),
        ).fetchall()
        shuttle["planned_loads"] = [dict(r) for r in planned_rows]
        shuttle["planned_seat_count"] = len(planned_rows)

        confirm_row = conn.execute(
            "SELECT * FROM shuttle_load_confirms WHERE shuttle_id=?", (shuttle["id"],)
        ).fetchone()
        shuttle["loading_confirmed"] = confirm_row is not None
        if confirm_row:
            shuttle["loading_confirmation"] = dict(confirm_row)
            load_rows = conn.execute(
                """
                SELECT sl.asset_id, sl.confirmed_at_minute, a.label AS asset_label
                  FROM shuttle_loads sl JOIN assets a ON a.asset_id=sl.asset_id
                 WHERE sl.shuttle_id=? ORDER BY sl.id
                """,
                (shuttle["id"],),
            ).fetchall()
            shuttle["confirmed_loads"] = [dict(r) for r in load_rows]
            shuttle["confirmed_asset_ids"] = [r["asset_id"] for r in load_rows]
            shuttle["confirmed_seat_count"] = len(load_rows)
        else:
            shuttle["loading_confirmation"] = None
            shuttle["confirmed_loads"] = []
            shuttle["confirmed_asset_ids"] = []
            shuttle["confirmed_seat_count"] = 0

        receipt_row = conn.execute(
            "SELECT * FROM shuttle_receipts WHERE shuttle_id=?", (shuttle["id"],)
        ).fetchone()
        shuttle["receipt"] = dict(receipt_row) if receipt_row else None
        shuttle["signed"] = receipt_row is not None

        if receipt_row:
            state = "signed"
        elif confirm_row:
            state = "loading-confirmed"
        elif now >= shuttle["depart_minute"]:
            state = "departed-unconfirmed" if now > shuttle["depart_minute"] else "departure-minute"
        else:
            state = "planned"
        shuttle["state"] = state
        shuttle["clock_minute"] = now
        occupancy = shuttle["confirmed_seat_count"] if confirm_row else shuttle["planned_seat_count"]
        shuttle["occupied_seats"] = occupancy
        shuttle["remaining_seats"] = max(0, int(shuttle["capacity"]) - occupancy)
        return shuttle

    def get_shuttle(self, shuttle_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM shuttles WHERE id=?", (str(shuttle_id),)).fetchone()
            if not row:
                raise NotFoundError("班车", shuttle_id)
            return self._serialize_shuttle(conn, row)

    def list_shuttles(self, *, campus_id: str | None = None,
                      origin_campus_id: str | None = None,
                      destination_campus_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM shuttles"
        clauses: list[str] = []
        params: list[Any] = []
        if campus_id:
            clauses.append("(origin_campus_id=? OR destination_campus_id=?)")
            params.extend([campus_id, campus_id])
        if origin_campus_id:
            clauses.append("origin_campus_id=?")
            params.append(origin_campus_id)
        if destination_campus_id:
            clauses.append("destination_campus_id=?")
            params.append(destination_campus_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY depart_minute, id"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._serialize_shuttle(conn, row) for row in rows]

    def confirm_shuttle_loading(self, shuttle_id: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        explicit_ids = data.get("asset_ids")
        with self.db.transaction() as conn:
            shuttle = conn.execute("SELECT * FROM shuttles WHERE id=?", (str(shuttle_id),)).fetchone()
            if not shuttle:
                raise NotFoundError("班车", shuttle_id)
            sid = shuttle["id"]
            if conn.execute("SELECT 1 FROM shuttle_load_confirms WHERE shuttle_id=?", (sid,)).fetchone():
                raise ConflictError("该班车已经确认过实装清单，每趟车只能确认一次",
                                    code="shuttle-already-confirmed")
            now = self._clock_minute(conn)
            if now < shuttle["depart_minute"]:
                raise ServiceError(
                    f"还未到出发分钟 {shuttle['depart_minute']}（当前时钟 {now}），不能确认装车",
                    status=409, code="departure-not-reached",
                    details={"depart_minute": shuttle["depart_minute"], "clock_minute": now},
                )

            plan_rows = conn.execute(
                "SELECT asset_id FROM plan_legs WHERE shuttle_id=? ORDER BY id", (sid,)
            ).fetchall()
            planned_ids = list(dict.fromkeys(r["asset_id"] for r in plan_rows))

            if explicit_ids is not None:
                candidates = [str(a) for a in explicit_ids]
                if len(candidates) != len(set(candidates)):
                    raise ServiceError("实装清单中不能重复同一实体", status=400, code="bad_request")
                not_in_plan = [aid for aid in candidates if aid not in planned_ids]
                if not_in_plan:
                    raise ServiceError(
                        "指定的实装实体必须来自现行装载安排",
                        status=409, code="asset-not-in-current-plan",
                        details={"not_in_plan": not_in_plan, "planned_asset_ids": planned_ids},
                    )
                candidate_ids = candidates
            else:
                candidate_ids = planned_ids

            manifest: list[str] = []
            skipped: list[dict[str, Any]] = []
            for aid in candidate_ids:
                event = self._latest_event(conn, aid)
                physically_here = (
                    event is not None
                    and event["kind"] in ("registered", "signed", "returned", "recovered")
                    and event["campus_id"] == shuttle["origin_campus_id"]
                )
                if physically_here:
                    manifest.append(aid)
                else:
                    skipped.append({"asset_id": aid, "reason": "not-at-origin-campus",
                                    "latest_event": dict(event) if event else None})

            if len(manifest) > int(shuttle["capacity"]):
                raise ConflictError(
                    f"实装 {len(manifest)} 件超过班车容量 {shuttle['capacity']}",
                    code="shuttle-capacity-exceeded",
                )

            now_ts = utc_now()
            conn.execute(
                """
                INSERT INTO shuttle_load_confirms (shuttle_id, confirmed_at_minute, confirmed_at, note)
                VALUES (?, ?, ?, ?)
                """,
                (sid, now, now_ts, data.get("note")),
            )
            for aid in manifest:
                conn.execute(
                    """
                    INSERT INTO shuttle_loads (shuttle_id, asset_id, confirmed_at_minute)
                    VALUES (?, ?, ?)
                    """,
                    (sid, aid, now),
                )
                conn.execute(
                    """
                    INSERT INTO asset_location_events
                        (asset_id, minute, kind, campus_id, shuttle_id, reservation_id,
                         detail_json, created_at)
                    VALUES (?, ?, 'loaded', NULL, ?, NULL, ?, ?)
                    """,
                    (aid, now, sid, _json_dumps({"shuttle_id": sid, "loaded_at_minute": now}), now_ts),
                )
            self._audit(conn, "shuttle-loading-confirmed", "shuttle", sid, {
                "clock_minute": now, "manifest": manifest, "skipped": skipped,
                "capacity": shuttle["capacity"],
            })
            summary = self._replan(conn, reason=f"shuttle-loading-confirmed:{sid}")
        result = self.get_shuttle(sid)
        result["replan"] = summary
        result["skipped_planned_assets"] = skipped
        return result

    def sign_shuttle_receipt(self, shuttle_id: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        with self.db.transaction() as conn:
            shuttle = conn.execute("SELECT * FROM shuttles WHERE id=?", (str(shuttle_id),)).fetchone()
            if not shuttle:
                raise NotFoundError("班车", shuttle_id)
            sid = shuttle["id"]
            confirm = conn.execute(
                "SELECT 1 FROM shuttle_load_confirms WHERE shuttle_id=?", (sid,)
            ).fetchone()
            if not confirm:
                raise ConflictError("班车尚未确认实装清单，不能整车签收",
                                    code="loading-not-confirmed")
            if conn.execute("SELECT 1 FROM shuttle_receipts WHERE shuttle_id=?", (sid,)).fetchone():
                raise ConflictError("该班车已经整车签收，不能重复签收",
                                    code="shuttle-already-signed")
            now = self._clock_minute(conn)
            if now < shuttle["arrive_minute"]:
                raise ServiceError(
                    f"签收不得早于计划到达分钟 {shuttle['arrive_minute']}（当前时钟 {now}）",
                    status=409, code="arrival-not-reached",
                    details={"arrive_minute": shuttle["arrive_minute"], "clock_minute": now},
                )
            now_ts = utc_now()
            conn.execute(
                """
                INSERT INTO shuttle_receipts (shuttle_id, signed_at_minute, signed_at, note)
                VALUES (?, ?, ?, ?)
                """,
                (sid, now, now_ts, data.get("note")),
            )
            load_rows = conn.execute(
                "SELECT asset_id FROM shuttle_loads WHERE shuttle_id=? ORDER BY id", (sid,)
            ).fetchall()
            for row in load_rows:
                aid = row["asset_id"]
                conn.execute(
                    """
                    INSERT INTO asset_location_events
                        (asset_id, minute, kind, campus_id, shuttle_id, reservation_id,
                         detail_json, created_at)
                    VALUES (?, ?, 'signed', ?, ?, NULL, ?, ?)
                    """,
                    (aid, now, shuttle["destination_campus_id"], sid,
                     _json_dumps({"shuttle_id": sid, "signed_at_minute": now}), now_ts),
                )
            self._audit(conn, "shuttle-receipt-signed", "shuttle", sid, {
                "clock_minute": now,
                "destination_campus_id": shuttle["destination_campus_id"],
                "assets": [r["asset_id"] for r in load_rows],
            })
            summary = self._replan(conn, reason=f"shuttle-receipt-signed:{sid}")
        result = self.get_shuttle(sid)
        result["replan"] = summary
        return result

    # ------------------------------------------------------------ reservations

    def _combo_qualifies(self, conn: Any, combination_id: str) -> tuple[bool, str | None]:
        combo = conn.execute(
            "SELECT status FROM combinations WHERE id=?", (combination_id,)
        ).fetchone()
        if combo is None:
            return False, "combination-missing"
        if combo["status"] != "issued":
            return False, f"combination-{combo['status']}"
        evaluation = conn.execute(
            "SELECT ok, reason FROM state_evaluations WHERE combination_id=? ORDER BY id DESC LIMIT 1",
            (combination_id,),
        ).fetchone()
        if evaluation is None or not bool(evaluation["ok"]):
            return False, (evaluation["reason"] if evaluation else "no-evaluation") or "not-guaranteed"
        return True, None

    def _combo_asset_ids(self, conn: Any, combination_id: str) -> list[str]:
        return [
            row["asset_id"]
            for row in conn.execute(
                "SELECT asset_id FROM combination_items WHERE combination_id=? ORDER BY position",
                (combination_id,),
            ).fetchall()
        ]

    def create_reservation(self, data: dict[str, Any]) -> dict[str, Any]:
        combination_id = data.get("combination_id")
        campus_id = data.get("campus_id") or data.get("use_campus_id")
        if not combination_id:
            raise ServiceError("combination_id（已签发配组）不能为空", status=400, code="bad_request")
        if not campus_id:
            raise ServiceError("campus_id（使用校区）不能为空", status=400, code="bad_request")
        campus_id = str(campus_id)
        self.get_campus(campus_id)
        combo = self.get_combination(str(combination_id))
        rid = str(data.get("reservation_id") or data.get("id") or _new_id("RES")).strip()
        start = _minute(data.get("start_minute", data.get("start")), "start_minute")
        end = _minute(data.get("end_minute", data.get("end")), "end_minute")
        if end <= start:
            raise ServiceError("使用终点必须晚于使用起点", status=400,
                               code="reservation-window-invalid",
                               details={"start_minute": start, "end_minute": end})

        with self.db.connect() as conn:
            now = self._clock_minute(conn)
            if start < now:
                raise ServiceError(
                    f"使用起点 {start} 不得早于当前时钟分钟 {now}",
                    status=400, code="start-before-current-minute",
                    details={"start_minute": start, "clock_minute": now},
                )
            if conn.execute("SELECT 1 FROM reservations WHERE id=?", (rid,)).fetchone():
                raise ConflictError(f"预约编号已存在: {rid}", code="reservation-exists")
            qualifies, reason = self._combo_qualifies(conn, str(combination_id))
            asset_ids = self._combo_asset_ids(conn, str(combination_id))
            circulating: set[str] = set()
            if asset_ids:
                placeholders = ",".join("?" for _ in asset_ids)
                circulating = {
                    row["asset_id"]
                    for row in conn.execute(
                        f"SELECT asset_id FROM circulation_assets WHERE asset_id IN ({placeholders})",
                        asset_ids,
                    ).fetchall()
                }
        if not qualifies:
            raise ConflictError(
                "该配组当前不具备量程资格（已暂停或证据不足），不能发起跨校借用预约",
                code="combination-not-qualified",
                details={"combination_id": combination_id, "reason": reason},
            )
        missing_circ = [aid for aid in asset_ids if aid not in circulating]
        if missing_circ:
            raise ConflictError(
                "配组中的实体尚未全部登记跨校周转，不能通过班车流转预约",
                code="assets-not-in-circulation",
                details={"missing_asset_ids": missing_circ},
            )

        # Optional guarantee request.  Absent/null => ordinary reservation on
        # the original flow; a present payload must cover every group item.
        guarantee_spec = self.parse_guarantee_spec(data, asset_ids)

        note = data.get("note")
        with self.db.transaction() as conn:
            now_minute = self._clock_minute(conn)
            seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM reservations").fetchone()
            seq = int(seq_row["m"]) + 1
            conn.execute(
                """
                INSERT INTO reservations
                    (id, combination_id, class_id, campus_id, start_minute, end_minute, seq,
                     status, wait_reason, decision_json, created_at, created_minute, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'waiting', NULL, ?, ?, ?, ?)
                """,
                (rid, str(combination_id), combo["class_id"], campus_id, start, end, seq,
                 _json_dumps({"requested": True,
                              "guaranteed": guarantee_spec is not None}),
                 utc_now(), now_minute, note),
            )
            if guarantee_spec is not None:
                # Unknown accounts raise NotFound and roll back the reservation
                # insert too, so a malformed guarantee never leaves a booking.
                self.insert_guarantee_spec(conn, rid, guarantee_spec)
            self._audit(conn, "reservation-requested", "reservation", rid, {
                "combination_id": combination_id, "class_id": combo["class_id"],
                "campus_id": campus_id, "start_minute": start, "end_minute": end,
                "seq": seq, "created_minute": now_minute,
                "guaranteed": guarantee_spec is not None,
                "guarantee_items": guarantee_spec or [],
            })
            summary = self._replan(conn, reason=f"reservation-created:{rid}")
        return self.get_reservation(rid)

    def _latest_event(self, conn: Any, asset_id: str) -> Any:
        return conn.execute(
            "SELECT * FROM asset_location_events WHERE asset_id=? ORDER BY id DESC LIMIT 1",
            (asset_id,),
        ).fetchone()

    def _initial_state(self, conn: Any, asset_id: str, now: int) -> InitialState:
        # An unresolved loss record is the strongest block: the entity cannot
        # be routed, loaded or used by any reservation until a forced claim
        # settles it and writes a 'recovered' location event.
        open_loss = conn.execute(
            """
            SELECT id, loss_case_id, reservation_id
              FROM loss_items
             WHERE asset_id=? AND status='open'
             ORDER BY id DESC LIMIT 1
            """,
            (asset_id,),
        ).fetchone()
        if open_loss is not None:
            return InitialState(
                "blocked", reason="lost-unresolved",
                detail={"loss_item_id": open_loss["id"],
                        "loss_case_id": open_loss["loss_case_id"],
                        "reservation_id": open_loss["reservation_id"]},
            )
        event = self._latest_event(conn, asset_id)
        if event is None:
            reg = conn.execute(
                "SELECT * FROM circulation_assets WHERE asset_id=?", (asset_id,)
            ).fetchone()
            if reg:
                return InitialState("campus", reg["start_campus_id"], reg["registered_at_minute"])
            return InitialState("blocked", reason="not-in-circulation")
        kind = event["kind"]
        if kind in ("registered", "signed", "returned", "recovered"):
            return InitialState("campus", event["campus_id"], int(event["minute"]))
        if kind == "lost":
            return InitialState(
                "blocked", reason="lost-unresolved",
                detail={"reservation_id": event["reservation_id"]},
            )
        if kind == "loaded":
            shuttle = conn.execute("SELECT * FROM shuttles WHERE id=?",
                                   (event["shuttle_id"],)).fetchone()
            if shuttle is None:
                return InitialState("blocked", reason="shuttle-missing")
            receipt = conn.execute(
                "SELECT signed_at_minute FROM shuttle_receipts WHERE shuttle_id=?",
                (shuttle["id"],),
            ).fetchone()
            if receipt:
                return InitialState("campus", shuttle["destination_campus_id"],
                                    int(receipt["signed_at_minute"]))
            if now >= int(shuttle["arrive_minute"]):
                return InitialState(
                    "blocked", reason="shuttle-arrived-unsigned",
                    detail={"shuttle_id": shuttle["id"],
                            "planned_arrive_minute": shuttle["arrive_minute"],
                            "clock_minute": now},
                )
            return InitialState(
                "campus", shuttle["destination_campus_id"], int(shuttle["arrive_minute"]),
                detail={"projected": "planned-arrival", "shuttle_id": shuttle["id"]},
            )
        if kind == "picked_up":
            reservation = conn.execute(
                "SELECT * FROM reservations WHERE id=?", (event["reservation_id"],)
            ).fetchone()
            if reservation is None or reservation["status"] == "completed":
                return InitialState("campus", event["campus_id"], int(event["minute"]))
            if now >= int(reservation["end_minute"]):
                return InitialState(
                    "blocked", reason="reservation-overdue-not-returned",
                    detail={"reservation_id": reservation["id"],
                            "planned_end_minute": reservation["end_minute"],
                            "clock_minute": now},
                )
            return InitialState(
                "campus", reservation["campus_id"], int(reservation["end_minute"]),
                detail={"projected": "planned-end", "reservation_id": reservation["id"]},
            )
        return InitialState("blocked", reason=f"unknown-event:{kind}")

    def _location_view(self, conn: Any, asset_id: str, now: int) -> dict[str, Any]:
        event = self._latest_event(conn, asset_id)
        view: dict[str, Any] = {"asset_id": asset_id, "clock_minute": now, "location": None}
        if event is None:
            view["location"] = {"kind": "unknown", "reason": "no-location-event"}
            return view
        kind = event["kind"]
        location: dict[str, Any] = {
            "kind": {
                "registered": "at_campus",
                "signed": "at_campus",
                "returned": "at_campus",
                "recovered": "at_campus",
                "loaded": "in_transit",
                "picked_up": "in_use",
                "lost": "lost",
            }[kind],
            "since_minute": int(event["minute"]),
            "campus_id": event["campus_id"],
            "shuttle_id": event["shuttle_id"],
            "reservation_id": event["reservation_id"],
        }
        if event["campus_id"]:
            camp = conn.execute("SELECT name FROM campuses WHERE id=?",
                                (event["campus_id"],)).fetchone()
            location["campus_name"] = camp["name"] if camp else None
        if event["shuttle_id"]:
            shuttle = conn.execute("SELECT * FROM shuttles WHERE id=?",
                                   (event["shuttle_id"],)).fetchone()
            if shuttle:
                receipt = conn.execute(
                    "SELECT signed_at_minute FROM shuttle_receipts WHERE shuttle_id=?",
                    (shuttle["id"],),
                ).fetchone()
                location["shuttle"] = {
                    "id": shuttle["id"],
                    "origin_campus_id": shuttle["origin_campus_id"],
                    "destination_campus_id": shuttle["destination_campus_id"],
                    "depart_minute": shuttle["depart_minute"],
                    "arrive_minute": shuttle["arrive_minute"],
                    "signed": receipt is not None,
                    "signed_at_minute": receipt["signed_at_minute"] if receipt else None,
                }
                if kind == "loaded" and not receipt and now >= shuttle["arrive_minute"]:
                    location["status_hint"] = "arrived-awaiting-receipt"
                elif kind == "loaded":
                    location["status_hint"] = "in-transit"
        if kind == "picked_up" and event["reservation_id"]:
            reservation = conn.execute(
                "SELECT end_minute, status FROM reservations WHERE id=?",
                (event["reservation_id"],),
            ).fetchone()
            if reservation:
                location["reservation_end_minute"] = reservation["end_minute"]
                if reservation["status"] == "picked_up" and now >= reservation["end_minute"]:
                    location["status_hint"] = "usage-ended-awaiting-return"
                else:
                    location["status_hint"] = "in-use"
        if kind == "lost":
            location["status_hint"] = "declared-lost-unresolved"
            open_loss = conn.execute(
                """
                SELECT li.id AS loss_item_id, li.loss_case_id AS loss_case_id
                  FROM loss_items li
                 WHERE li.asset_id=? AND li.status='open'
                 ORDER BY li.id DESC LIMIT 1
                """,
                (asset_id,),
            ).fetchone()
            if open_loss:
                location["loss_item_id"] = open_loss["loss_item_id"]
                location["loss_case_id"] = open_loss["loss_case_id"]
        if kind == "recovered":
            location["status_hint"] = "recovered-to-circulation"
        view["location"] = location
        timeline = conn.execute(
            """
            SELECT id, minute, kind, campus_id, shuttle_id, reservation_id, detail_json, created_at
              FROM asset_location_events WHERE asset_id=? ORDER BY id
            """,
            (asset_id,),
        ).fetchall()
        view["timeline"] = []
        for item in timeline:
            entry = dict(item)
            entry["detail"] = json_loads(entry.pop("detail_json"))
            view["timeline"].append(entry)
        return view

    def asset_location(self, asset_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            if not conn.execute("SELECT 1 FROM assets WHERE asset_id=?", (str(asset_id),)).fetchone():
                raise NotFoundError("砝码", asset_id)
            circ = conn.execute(
                "SELECT * FROM circulation_assets WHERE asset_id=?", (str(asset_id),)
            ).fetchone()
            now = self._clock_minute(conn)
            view = self._location_view(conn, str(asset_id), now)
            view["in_circulation"] = circ is not None
            if circ:
                view["registered"] = dict(circ)
            return view

    def list_asset_locations(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            ids = [r["asset_id"] for r in conn.execute(
                "SELECT asset_id FROM circulation_assets ORDER BY asset_id"
            ).fetchall()]
            now = self._clock_minute(conn)
            return [self._location_view(conn, aid, now) for aid in ids]

    def list_assets_detailed(self) -> list[dict[str, Any]]:
        assets = self.list_assets()
        locations = {item["asset_id"]: item for item in self.list_asset_locations()}
        for asset in assets:
            view = locations.get(asset["asset_id"])
            asset["in_circulation"] = view is not None
            asset["circulation_location"] = view["location"] if view else None
        return assets

    def _serialize_reservation(self, conn: Any, row: Any, *, now: int | None = None) -> dict[str, Any]:
        reservation = dict(row)
        now = self._clock_minute(conn) if now is None else now
        if reservation.get("decision_json"):
            reservation["decision"] = json_loads(reservation.pop("decision_json"))
        else:
            reservation.pop("decision_json", None)
        campus = conn.execute("SELECT name FROM campuses WHERE id=?",
                              (reservation["campus_id"],)).fetchone()
        reservation["campus_name"] = campus["name"] if campus else None
        combo = conn.execute(
            """
            SELECT c.id, c.code, c.status, c.class_id, p.name AS project_name,
                   p.min_mass_g, p.max_mass_g
              FROM combinations c JOIN projects p ON p.id=c.project_id
             WHERE c.id=?
            """,
            (reservation["combination_id"],),
        ).fetchone()
        reservation["combination"] = dict(combo) if combo else None
        qualifies, reason = self._combo_qualifies(conn, reservation["combination_id"])
        reservation["qualification_current"] = qualifies
        reservation["qualification_reason"] = reason

        pickup = conn.execute(
            "SELECT * FROM reservation_pickups WHERE reservation_id=?", (reservation["id"],)
        ).fetchone()
        if pickup:
            pickup_items = [r["asset_id"] for r in conn.execute(
                "SELECT asset_id FROM reservation_pickup_items WHERE reservation_id=? ORDER BY id",
                (reservation["id"],),
            ).fetchall()]
            reservation["pickup"] = {"at_minute": pickup["picked_at_minute"],
                                     "at": pickup["picked_at"], "asset_ids": pickup_items,
                                     "note": pickup["note"]}
        else:
            reservation["pickup"] = None
        ret = conn.execute(
            "SELECT * FROM reservation_returns WHERE reservation_id=?", (reservation["id"],)
        ).fetchone()
        if ret:
            return_items = [r["asset_id"] for r in conn.execute(
                "SELECT asset_id FROM reservation_return_items WHERE reservation_id=? ORDER BY id",
                (reservation["id"],),
            ).fetchall()]
            reservation["return"] = {"at_minute": ret["returned_at_minute"],
                                     "at": ret["returned_at"], "asset_ids": return_items,
                                     "note": ret["note"]}
        else:
            reservation["return"] = None

        legs = conn.execute(
            """
            SELECT pl.asset_id, pl.shuttle_id, pl.leg_position,
                   pl.depart_minute, pl.arrive_minute,
                   s.origin_campus_id AS from_campus_id,
                   s.destination_campus_id AS to_campus_id
              FROM plan_legs pl JOIN shuttles s ON s.id=pl.shuttle_id
             WHERE pl.reservation_id=?
             ORDER BY pl.asset_id, pl.leg_position, pl.id
            """,
            (reservation["id"],),
        ).fetchall()
        routes: dict[str, list[dict[str, Any]]] = {}
        for leg in legs:
            item = dict(leg)
            routes.setdefault(leg["asset_id"], []).append(item)
        reservation["routes"] = routes
        reservation["plan_legs"] = [dict(leg) for leg in legs]

        asset_views = []
        for aid in self._combo_asset_ids(conn, reservation["combination_id"]):
            view = self._location_view(conn, aid, now)
            asset_views.append({"asset_id": aid, "location": view["location"]})
        reservation["asset_locations"] = asset_views

        loss_case_row = conn.execute(
            "SELECT id, status, registered_at_minute, closed_at_minute "
            "FROM loss_cases WHERE reservation_id=?",
            (reservation["id"],),
        ).fetchone()
        if loss_case_row is not None:
            item_counts = conn.execute(
                "SELECT status, COUNT(*) AS c FROM loss_items "
                "WHERE loss_case_id=? GROUP BY status",
                (loss_case_row["id"],),
            ).fetchall()
            counts = {row["status"]: int(row["c"]) for row in item_counts}
            reservation["loss_case"] = {
                "id": loss_case_row["id"],
                "status": loss_case_row["status"],
                "registered_at_minute": loss_case_row["registered_at_minute"],
                "closed_at_minute": loss_case_row["closed_at_minute"],
                "open_item_count": counts.get("open", 0),
                "recovered_item_count": counts.get("recovered", 0),
                "detail_path": f"/api/loss-cases/{loss_case_row['id']}",
            }
        else:
            reservation["loss_case"] = None

        # Guarantee commitments / per-item sources and release state.  None
        # for ordinary reservations that never submitted a guarantee request.
        reservation["guarantee"] = self._guarantee_reservation_view(conn, reservation["id"])

        status = reservation["status"]
        reservation["selected"] = status in ("confirmed", "picked_up")
        reservation["lifecycle"] = status
        reservation["clock_minute"] = now
        return reservation

    def get_reservation(self, reservation_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM reservations WHERE id=?",
                               (str(reservation_id),)).fetchone()
            if not row:
                raise NotFoundError("预约", reservation_id)
            return self._serialize_reservation(conn, row)

    def list_reservations(
        self,
        *,
        status: str | None = None,
        combination_id: str | None = None,
        campus_id: str | None = None,
        class_id: str | None = None,
        selected: bool | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM reservations"
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            if status not in ("waiting", "confirmed", "picked_up", "completed",
                               "cancelled", "expired"):
                raise ServiceError("未知预约状态", status=400, code="bad_request")
            clauses.append("status=?")
            params.append(status)
        if combination_id:
            clauses.append("combination_id=?")
            params.append(combination_id)
        if campus_id:
            clauses.append("campus_id=?")
            params.append(campus_id)
        if class_id:
            clauses.append("class_id=?")
            params.append(class_id)
        if selected is True:
            clauses.append("status IN ('confirmed','picked_up')")
        elif selected is False:
            clauses.append("status='waiting'")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY seq ASC, id ASC"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._serialize_reservation(conn, row) for row in rows]

    def cancel_reservation(self, reservation_id: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        reason = data.get("reason") or data.get("cancel_reason")
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM reservations WHERE id=?",
                               (str(reservation_id),)).fetchone()
            if not row:
                raise NotFoundError("预约", reservation_id)
            rid = row["id"]
            if row["status"] not in ("waiting", "confirmed"):
                raise ConflictError(
                    f"预约当前状态为 {row['status']}，只有未领预约可以取消",
                    code="reservation-not-cancellable",
                    details={"status": row["status"]},
                )
            now = self._clock_minute(conn)
            conn.execute(
                """
                UPDATE reservations
                   SET status='cancelled', cancelled_at_minute=?, cancelled_at=?, cancel_reason=?
                 WHERE id=?
                """,
                (now, utc_now(), reason, rid),
            )
            self._audit(conn, "reservation-cancelled", "reservation", rid, {
                "clock_minute": now, "reason": reason, "previous_status": row["status"],
            })
            summary = self._replan(conn, reason=f"reservation-cancelled:{rid}")
        result = self.get_reservation(rid)
        result["replan"] = summary
        return result

    def pickup_reservation(self, reservation_id: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM reservations WHERE id=?",
                               (str(reservation_id),)).fetchone()
            if not row:
                raise NotFoundError("预约", reservation_id)
            rid = row["id"]
            now = self._clock_minute(conn)
            if row["status"] != "confirmed":
                raise ConflictError(
                    f"预约当前状态为 {row['status']}；只有仍受承诺（confirmed）的预约才能整组实领",
                    code="reservation-not-confirmed",
                    details={"status": row["status"]},
                )
            if now < int(row["start_minute"]):
                raise ServiceError(
                    f"尚未到预约开始分钟 {row['start_minute']}（当前 {now}）",
                    status=409, code="pickup-before-start",
                    details={"start_minute": row["start_minute"], "clock_minute": now},
                )
            qualifies, qreason = self._combo_qualifies(conn, row["combination_id"])
            if not qualifies:
                raise ConflictError(
                    "配组当前不具备量程资格，不能实领；校准停用不改变已实领事实，但会阻止新的实领",
                    code="combination-not-qualified",
                    details={"combination_id": row["combination_id"], "reason": qreason},
                )
            asset_ids = self._combo_asset_ids(conn, row["combination_id"])
            if asset_ids:
                placeholders = ",".join("?" for _ in asset_ids)
                lost_open = [
                    r["asset_id"]
                    for r in conn.execute(
                        f"""
                        SELECT asset_id FROM loss_items
                         WHERE status='open' AND asset_id IN ({placeholders})
                         ORDER BY id
                        """,
                        asset_ids,
                    ).fetchall()
                ]
                if lost_open:
                    raise ConflictError(
                        "配组中存在已登记但尚未查清找回的遗失实体，不能整组实领；"
                        "须先通过多校区拾获报告认领结清",
                        code="asset-lost-unresolved",
                        details={"reservation_id": rid, "lost_asset_ids": lost_open},
                    )
            missing: list[dict[str, Any]] = []
            for aid in asset_ids:
                event = self._latest_event(conn, aid)
                arrived = (
                    event is not None
                    and event["kind"] in ("registered", "signed", "returned", "recovered")
                    and event["campus_id"] == row["campus_id"]
                )
                if not arrived:
                    missing.append({
                        "asset_id": aid,
                        "latest_event": dict(event) if event else None,
                        "required_campus_id": row["campus_id"],
                    })
            if missing:
                raise ConflictError(
                    "配组实体尚未在使用校区整组到齐，不能实领（实体不可替换，须整组到齐）",
                    code="group-not-arrived",
                    details={"campus_id": row["campus_id"], "missing_assets": missing},
                )

            # Whole-set pickup freezes the actual guarantee sources and their
            # per-item occupied amounts in the same transaction; afterwards
            # the accounts can no longer be changed for this reservation.
            guarantee_locked = self.lock_reservation_guarantees(conn, rid, now)

            now_ts = utc_now()
            conn.execute(
                "INSERT INTO reservation_pickups (reservation_id, picked_at_minute, picked_at, note) VALUES (?, ?, ?, ?)",
                (rid, now, now_ts, data.get("note")),
            )
            for aid in asset_ids:
                conn.execute(
                    "INSERT INTO reservation_pickup_items (reservation_id, asset_id) VALUES (?, ?)",
                    (rid, aid),
                )
                conn.execute(
                    """
                    INSERT INTO asset_location_events
                        (asset_id, minute, kind, campus_id, shuttle_id, reservation_id,
                         detail_json, created_at)
                    VALUES (?, ?, 'picked_up', ?, NULL, ?, ?, ?)
                    """,
                    (aid, now, row["campus_id"], rid,
                     _json_dumps({"reservation_id": rid, "picked_at_minute": now}), now_ts),
                )
            conn.execute(
                "UPDATE reservations SET status='picked_up', wait_reason=NULL WHERE id=?",
                (rid,),
            )
            self._audit(conn, "reservation-picked-up", "reservation", rid, {
                "clock_minute": now, "campus_id": row["campus_id"], "asset_ids": asset_ids,
                "guarantee_locked": guarantee_locked,
            })
            summary = self._replan(conn, reason=f"reservation-pickup:{rid}")
        result = self.get_reservation(rid)
        result["replan"] = summary
        if guarantee_locked is not None:
            result["guarantee_lock"] = guarantee_locked
        return result

    def return_reservation(self, reservation_id: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM reservations WHERE id=?",
                               (str(reservation_id),)).fetchone()
            if not row:
                raise NotFoundError("预约", reservation_id)
            rid = row["id"]
            loss_case = conn.execute(
                "SELECT id, status FROM loss_cases WHERE reservation_id=?", (rid,)
            ).fetchone()
            if loss_case is not None:
                raise ConflictError(
                    "该预约已办理遗失登记并进入遗失处置，不再办理普通整组归还；"
                    "已归还实体已在归还校区入周转，遗失项请通过拾获报告认领结清",
                    code="reservation-in-loss-processing",
                    details={"reservation_id": rid,
                             "loss_case_id": loss_case["id"],
                             "loss_case_status": loss_case["status"]},
                )
            if row["status"] == "completed":
                raise ConflictError("该预约已经整组实还，不能重复归还",
                                    code="reservation-already-returned")
            if row["status"] != "picked_up":
                raise ConflictError(
                    f"预约当前状态为 {row['status']}，只有已实领（picked_up）的预约才能整组实还",
                    code="reservation-not-picked-up",
                    details={"status": row["status"]},
                )
            now = self._clock_minute(conn)
            if now < int(row["end_minute"]):
                raise ServiceError(
                    f"未到计划结束分钟 {row['end_minute']}（当前 {now}）；结束分钟或之后才能整组实还",
                    status=409, code="return-before-end",
                    details={"end_minute": row["end_minute"], "clock_minute": now},
                )
            asset_ids = [
                r["asset_id"]
                for r in conn.execute(
                    "SELECT asset_id FROM reservation_pickup_items WHERE reservation_id=? ORDER BY id",
                    (rid,),
                ).fetchall()
            ]
            now_ts = utc_now()
            conn.execute(
                "INSERT INTO reservation_returns (reservation_id, returned_at_minute, returned_at, note) VALUES (?, ?, ?, ?)",
                (rid, now, now_ts, data.get("note")),
            )
            for aid in asset_ids:
                conn.execute(
                    "INSERT INTO reservation_return_items (reservation_id, asset_id) VALUES (?, ?)",
                    (rid, aid),
                )
                conn.execute(
                    """
                    INSERT INTO asset_location_events
                        (asset_id, minute, kind, campus_id, shuttle_id, reservation_id,
                         detail_json, created_at)
                    VALUES (?, ?, 'returned', ?, NULL, ?, ?, ?)
                    """,
                    (aid, now, row["campus_id"], rid,
                     _json_dumps({"reservation_id": rid, "returned_at_minute": now}), now_ts),
                )
            conn.execute("UPDATE reservations SET status='completed' WHERE id=?", (rid,))
            # A normal whole-group return releases the whole group's locked
            # guarantee shares in the same transaction as the handover.
            guarantee_release = self.release_all_reservation_guarantees(
                conn, rid, minute=now, reason="whole-return", ref=rid
            )
            self._audit(conn, "reservation-returned", "reservation", rid, {
                "clock_minute": now, "campus_id": row["campus_id"], "asset_ids": asset_ids,
                "guarantee_release": guarantee_release,
            })
            summary = self._replan(conn, reason=f"reservation-return:{rid}")
        result = self.get_reservation(rid)
        result["replan"] = summary
        result["guarantee_release"] = guarantee_release
        return result

    # ------------------------------------------------------------- replanning

    def replan_circulation(self, reason: str = "manual-replan") -> dict[str, Any]:
        with self.db.transaction() as conn:
            return self._replan(conn, reason=reason)

    def _solve_for(self, conn: Any, reservation_rows: Sequence[Any],
                   shuttles: dict[str, ShuttleInfo], now: int):
        tasks_by_asset: dict[str, list[UsageTask]] = {}
        involved: set[str] = set()
        for reservation in reservation_rows:
            assets = self._combo_asset_ids(conn, reservation["combination_id"])
            for aid in assets:
                involved.add(aid)
                tasks_by_asset.setdefault(aid, []).append(UsageTask(
                    reservation_id=reservation["id"],
                    asset_id=aid,
                    campus_id=reservation["campus_id"],
                    start_minute=int(reservation["start_minute"]),
                    end_minute=int(reservation["end_minute"]),
                    seq=int(reservation["seq"]),
                    locked=(reservation["status"] == "picked_up"),
                ))
        initial_by_asset = {aid: self._initial_state(conn, aid, now) for aid in involved}
        return solve_plan(
            tasks_by_asset=tasks_by_asset,
            initial_by_asset=initial_by_asset,
            shuttles=shuttles,
            now_minute=now,
        )

    def _replan(self, conn: Any, *, reason: str) -> dict[str, Any]:
        now = self._clock_minute(conn)

        # Un-picked orders whose pickup minute has passed expire.
        expiry = conn.execute(
            """
            UPDATE reservations
               SET status='expired', wait_reason='pickup-window-passed', decision_json=?
             WHERE status IN ('waiting', 'confirmed') AND start_minute < ?
            """,
            (_json_dumps({"selected": False, "reason": "pickup-window-passed",
                          "at_minute": now, "trigger": reason}), now),
        )
        expired_count = expiry.rowcount

        rows = conn.execute("SELECT * FROM reservations ORDER BY seq ASC, id ASC").fetchall()

        # Confirmed trips are frozen facts and never receive new plan legs.
        shuttle_rows = conn.execute(
            """
            SELECT s.* FROM shuttles s
             WHERE NOT EXISTS (
                       SELECT 1 FROM shuttle_load_confirms c WHERE c.shuttle_id = s.id
                   )
            """
        ).fetchall()
        shuttles = {
            row["id"]: ShuttleInfo(
                id=row["id"], origin=row["origin_campus_id"],
                destination=row["destination_campus_id"],
                depart=int(row["depart_minute"]), arrive=int(row["arrive_minute"]),
                capacity=int(row["capacity"]),
            )
            for row in shuttle_rows
        }

        active = [r for r in rows if r["status"] in ("waiting", "confirmed")]
        # A reservation that went through loss registration is no longer a
        # whole-group commitment: the returned subset was released by
        # 'returned' ledger events and the lost subset stays blocked via
        # open loss_items (see _initial_state).  Its past usage task must not
        # keep blocking later orders for the returned entities.
        loss_reservation_ids = {
            row["reservation_id"]
            for row in conn.execute("SELECT reservation_id FROM loss_cases").fetchall()
        }
        locked = [
            r for r in rows
            if r["status"] == "picked_up" and r["id"] not in loss_reservation_ids
        ]

        # Guarantee ledger context: fixed locked (actually picked-up and not
        # yet released) occupancy plus the per-item funding requests of every
        # guaranteed reservation.  Planned shares are rebuilt from scratch on
        # every replan, so un-received sources may always be reconfigured.
        g_quotas, g_locked_usage, g_requests = self.guarantee_context(conn)
        g_accepted: list[Any] = []
        g_assignment: dict[tuple[str, str, str], int] | None = None

        selected: list[Any] = []
        decisions: dict[str, dict[str, Any]] = {}
        for reservation in active:
            qualifies, qreason = self._combo_qualifies(conn, reservation["combination_id"])
            if not qualifies:
                decisions[reservation["id"]] = {
                    "selected": False, "reason": "combination-not-qualified",
                    "detail": {"combination_reason": qreason},
                }
                continue
            outcome = self._solve_for(conn, [*locked, *selected, reservation], shuttles, now)
            if not outcome.feasible:
                detail: dict[str, Any] = {}
                if outcome.blocked_assets:
                    detail["blocked_assets"] = outcome.blocked_assets
                if outcome.overlap_assets:
                    detail["overlap_assets"] = outcome.overlap_assets
                if outcome.no_route_gaps:
                    detail["unreachable"] = outcome.no_route_gaps[:10]
                decisions[reservation["id"]] = {
                    "selected": False,
                    "reason": outcome.failure or "infeasible",
                    "detail": detail,
                }
                continue

            guarantee_items = g_requests.get(reservation["id"])
            if guarantee_items is not None:
                # Simultaneous guarantee for every accepted guaranteed order
                # plus this candidate.  Solving the whole set (rather than
                # greedy per order) lets earlier un-picked shares be moved so
                # a later single-account order can still be committed.
                trial = [
                    (r["id"], g_requests[r["id"]]) for r in g_accepted
                ] + [(reservation["id"], guarantee_items)]
                assignment, g_diag = solve_guarantee_allocation(
                    quotas=g_quotas, locked_usage=g_locked_usage, requests=trial
                )
                if assignment is None:
                    decisions[reservation["id"]] = {
                        "selected": False,
                        "reason": "guarantee-capacity-conflict",
                        "detail": {"guarantee": g_diag},
                    }
                    continue
                g_accepted.append(reservation)
                g_assignment = assignment
            selected.append(reservation)
            decisions[reservation["id"]] = {"selected": True, "reason": None, "detail": {}}

        final_outcome = self._solve_for(conn, [*locked, *selected], shuttles, now)

        # Rebuild the current arrangement for live orders; keep historical legs
        # of picked-up/completed orders as their handoff record.
        conn.execute(
            """
            DELETE FROM plan_legs
             WHERE reservation_id IN (
                 SELECT id FROM reservations WHERE status IN ('waiting', 'confirmed', 'cancelled', 'expired')
             )
            """
        )
        leg_count = 0
        if final_outcome.feasible:
            for leg in final_outcome.legs:
                conn.execute(
                    """
                    INSERT INTO plan_legs
                        (reservation_id, asset_id, shuttle_id, leg_position,
                         depart_minute, arrive_minute)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (leg.reservation_id, leg.asset_id, leg.shuttle_id, leg.leg_position,
                     leg.depart_minute, leg.arrive_minute),
                )
                leg_count += 1

        # Rebuild reconfigurable guarantee commitments for the selected
        # guaranteed orders.  Locked rows of picked-up reservations are never
        # touched here; stale planned shares of demoted/cancelled/expired
        # orders are removed by the DELETE inside this helper.
        guarantee_allocation_count = self.replace_planned_allocations(
            conn, g_assignment, now
        )
        guaranteed_selected_ids = [r["id"] for r in g_accepted]
        guarantee_waiting_ids = [
            r["id"] for r in active
            if r["id"] in g_requests and decisions[r["id"]]["reason"]
            == "guarantee-capacity-conflict"
        ]

        selected_ids = {r["id"] for r in selected}
        waiting_ids: list[str] = []
        for reservation in active:
            decision = decisions[reservation["id"]]
            if decision["selected"]:
                conn.execute(
                    "UPDATE reservations SET status='confirmed', wait_reason=NULL, decision_json=? WHERE id=?",
                    (_json_dumps({"selected": True, "reason": None, "at_minute": now,
                                   "trigger": reason}), reservation["id"]),
                )
            else:
                waiting_ids.append(reservation["id"])
                payload = {"selected": False, "at_minute": now, "trigger": reason,
                           **decision["detail"]}
                conn.execute(
                    "UPDATE reservations SET status='waiting', wait_reason=?, decision_json=? WHERE id=?",
                    (decision["reason"], _json_dumps(payload), reservation["id"]),
                )

        self._audit(conn, "circulation-replanned", "system", None, {
            "reason": reason, "clock_minute": now,
            "selected_reservation_ids": [r["id"] for r in selected],
            "waiting_reservation_ids": waiting_ids,
            "expired_count": expired_count,
            "plan_leg_count": leg_count,
            "final_feasible": final_outcome.feasible,
            "guaranteed_selected_reservation_ids": guaranteed_selected_ids,
            "guarantee_waiting_reservation_ids": guarantee_waiting_ids,
            "planned_guarantee_allocation_count": guarantee_allocation_count,
        })
        return {
            "clock_minute": now,
            "reason": reason,
            "selected_reservation_ids": [r["id"] for r in selected],
            "waiting_reservation_ids": waiting_ids,
            "expired_reservation_count": expired_count,
            "plan_leg_count": leg_count,
            "feasible": final_outcome.feasible,
            "guaranteed_selected_reservation_ids": guaranteed_selected_ids,
            "guarantee_waiting_reservation_ids": guarantee_waiting_ids,
            "planned_guarantee_allocation_count": guarantee_allocation_count,
        }

    # -------------------------------------------------------------- overview

    def circulation_overview(self) -> dict[str, Any]:
        clock = self.get_clock()
        campuses = self.list_campuses()
        shuttles = self.list_shuttles()
        reservations = self.list_reservations()
        locations = self.list_asset_locations()
        status_counts: dict[str, int] = {}
        for reservation in reservations:
            status_counts[reservation["status"]] = status_counts.get(reservation["status"], 0) + 1
        location_counts: dict[str, int] = {}
        for view in locations:
            kind = (view.get("location") or {}).get("kind", "unknown")
            location_counts[kind] = location_counts.get(kind, 0) + 1
        return {
            "clock": clock,
            "campuses": campuses,
            "shuttles": shuttles,
            "reservations": reservations,
            "circulation_asset_count": len(locations),
            "asset_location_counts": location_counts,
            "reservation_status_counts": status_counts,
        }


def json_loads(value: str | None) -> Any:
    import json

    if not value:
        return {}
    return json.loads(value)
