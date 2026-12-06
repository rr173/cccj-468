"""Application service and business rules for the weight laboratory."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Iterable, Sequence

from .db import Database
from .evaluation import evaluate_selection, utc_now
from .solver import as_fraction, decimal_text


class ServiceError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: int = 400,
        code: str = "bad_request",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.details = details or {}


class NotFoundError(ServiceError):
    def __init__(self, entity: str, entity_id: Any) -> None:
        super().__init__(f"{entity} not found: {entity_id}", status=404, code="not_found")


class ConflictError(ServiceError):
    def __init__(self, message: str, *, code: str = "conflict", details: dict[str, Any] | None = None) -> None:
        super().__init__(message, status=409, code=code, details=details)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class LabService:
    def __init__(self, database: str | Database = "weight_lab.db") -> None:
        self.db = database if isinstance(database, Database) else Database(database)
        self.db.initialize()

    # ------------------------------------------------------------------ audit

    def _audit(
        self,
        conn: sqlite3.Connection,
        action: str,
        entity_type: str,
        entity_id: str | None,
        details: dict[str, Any],
        *,
        actor: str = "local-teacher",
    ) -> None:
        conn.execute(
            """
            INSERT INTO audit_events
                (occurred_at, actor, action, entity_type, entity_id, details_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (utc_now(), actor, action, entity_type, str(entity_id) if entity_id is not None else None,
             _json_dumps(details)),
        )

    def list_audit_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (min(max(limit, 1), 1000),)
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["details"] = json.loads(item.pop("details_json"))
            result.append(item)
        return result

    # ---------------------------------------------------------------- classes

    def create_class(self, class_id: str | None = None, name: str | None = None) -> dict[str, Any]:
        if not name or not str(name).strip():
            raise ServiceError("班级名称不能为空")
        cid = class_id or _new_id("CLASS")
        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM classes WHERE id=?", (cid,)).fetchone():
                raise ConflictError(f"班级编号已存在: {cid}")
            conn.execute(
                "INSERT INTO classes (id, name, created_at) VALUES (?, ?, ?)",
                (cid, str(name).strip(), utc_now()),
            )
            self._audit(conn, "class-created", "class", cid, {"name": name})
        return self.get_class(cid)

    def list_classes(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM projects p WHERE p.class_id=c.id) AS project_count,
                       (SELECT COUNT(*) FROM combinations cb WHERE cb.class_id=c.id) AS combination_count,
                       (SELECT COUNT(*) FROM issue_lines il
                          JOIN issue_batches ib ON ib.id=il.batch_id
                         WHERE il.class_id=c.id AND il.returned_at IS NULL) AS held_asset_count
                FROM classes c ORDER BY c.created_at, c.id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_class(self, class_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
        if not row:
            raise NotFoundError("班级", class_id)
        return dict(row)

    # --------------------------------------------------------------- projects

    def create_project(
        self,
        class_id: str,
        name: str | None,
        min_mass_g: object,
        max_mass_g: object,
        *,
        project_id: str | None = None,
        code: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        self.get_class(class_id)
        if not name or not str(name).strip():
            raise ServiceError("课题名称不能为空")
        try:
            low = as_fraction(min_mass_g)
            high = as_fraction(max_mass_g)
        except Exception as exc:
            raise ServiceError(f"课题质量区间必须是数值: {exc}") from exc
        if low > high:
            raise ServiceError("课题允许区间的下限不能大于上限")
        pid = project_id or _new_id("PROJ")
        pcode = code or pid
        now = utc_now()
        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM projects WHERE id=?", (pid,)).fetchone():
                raise ConflictError(f"课题编号已存在: {pid}")
            if conn.execute("SELECT 1 FROM projects WHERE code=?", (pcode,)).fetchone():
                raise ConflictError(f"课题代码已存在: {pcode}")
            conn.execute(
                """
                INSERT INTO projects
                    (id, class_id, code, name, min_mass_g, max_mass_g, description, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (pid, class_id, pcode, str(name).strip(), decimal_text(low), decimal_text(high), description, now),
            )
            self._audit(conn, "project-created", "project", pid,
                        {"class_id": class_id, "code": pcode, "range_g": [str(low), str(high)]})
        return self.get_project(pid)

    def list_projects(self, class_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM projects"
        params: tuple[Any, ...] = ()
        if class_id:
            self.get_class(class_id)
            sql += " WHERE class_id=?"
            params = (class_id,)
        sql += " ORDER BY created_at, id"
        with self.db.connect() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def get_project(self, project_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if not row:
            raise NotFoundError("课题", project_id)
        return dict(row)

    # ----------------------------------------------------------------- assets

    def register_asset(
        self,
        asset_id: str,
        *,
        label: str | None = None,
        nominal_mass_g: object | None = None,
        calibration_due_date: str | None = None,
    ) -> dict[str, Any]:
        if not asset_id or not str(asset_id).strip():
            raise ServiceError("砝码实体编号不能为空")
        aid = str(asset_id).strip()
        now = utc_now()
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM assets WHERE asset_id=?", (aid,)).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE assets
                       SET label=COALESCE(?, label),
                           nominal_mass_g=COALESCE(?, nominal_mass_g),
                           calibration_due_date=COALESCE(?, calibration_due_date),
                           updated_at=?
                     WHERE asset_id=?
                    """,
                    (label, str(nominal_mass_g) if nominal_mass_g is not None else None,
                     calibration_due_date, now, aid),
                )
                action = "asset-updated"
            else:
                conn.execute(
                    """
                    INSERT INTO assets
                        (asset_id, label, nominal_mass_g, calibration_state,
                         calibration_due_date, created_at, updated_at)
                    VALUES (?, ?, ?, 'valid', ?, ?, ?)
                    """,
                    (aid, label or aid,
                     str(nominal_mass_g) if nominal_mass_g is not None else None,
                     calibration_due_date, now, now),
                )
                action = "asset-registered"
            self._audit(conn, action, "asset", aid,
                        {"label": label or aid, "nominal_mass_g": nominal_mass_g})
        return self.get_asset(aid)

    def list_assets(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT a.*,
                       il.id AS active_issue_line_id,
                       il.class_id AS holder_class_id,
                       c.name AS holder_class_name,
                       il.issued_at AS held_since
                  FROM assets a
                  LEFT JOIN issue_lines il
                         ON il.asset_id = a.asset_id AND il.returned_at IS NULL
                  LEFT JOIN classes c ON c.id = il.class_id
                 ORDER BY a.asset_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_asset(self, asset_id: str) -> dict[str, Any]:
        assets = [asset for asset in self.list_assets() if asset["asset_id"] == asset_id]
        if not assets:
            raise NotFoundError("砝码", asset_id)
        return assets[0]

    def reconfigurable_pool(self, class_id: str) -> list[dict[str, Any]]:
        self.get_class(class_id)
        assets = self.list_assets()
        for asset in assets:
            holder = asset.get("holder_class_id")
            if holder == class_id:
                asset["pool_status"] = "held_by_class"
            elif holder:
                asset["pool_status"] = "held_by_other"
            else:
                asset["pool_status"] = "available"
        return assets

    # ------------------------------------------------------------- measurements

    def _measurement_from_payload(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ServiceError("测量请求必须是 JSON 对象")
        number = data.get("measurement_no")
        kind = data.get("kind")
        if not number or not str(number).strip():
            raise ServiceError("measurement_no（测量编号）不能为空")
        if kind not in ("individual", "difference", "sum"):
            raise ServiceError("kind 必须是 individual、difference 或 sum")
        try:
            lower = as_fraction(data.get("lower_g"))
            upper = as_fraction(data.get("upper_g"))
        except Exception as exc:
            raise ServiceError(f"质量上下界必须是数值: {exc}") from exc
        if lower > upper:
            raise ServiceError("测量下界不能大于上界")

        normalized: dict[str, Any] = {
            "measurement_no": str(number).strip(),
            "kind": kind,
            "lower_g": decimal_text(lower),
            "upper_g": decimal_text(upper),
            "unit": str(data.get("unit") or "g"),
            "observed_at": data.get("observed_at"),
            "note": data.get("note"),
            "version": data.get("version"),
        }
        if kind == "individual":
            aid = data.get("asset_id")
            if not aid:
                raise ServiceError("individual 测量必须指定 asset_id")
            normalized["asset_id"] = str(aid)
            normalized["asset_a_id"] = None
            normalized["asset_b_id"] = None
        else:
            a = data.get("asset_a_id")
            b = data.get("asset_b_id")
            if not a or not b:
                raise ServiceError(f"{kind} 测量必须指定 asset_a_id 和 asset_b_id")
            if str(a) == str(b):
                raise ServiceError("联合测量的两个砝码不能相同")
            normalized["asset_a_id"] = str(a)
            normalized["asset_b_id"] = str(b)
            normalized["asset_id"] = None
        return normalized

    def _insert_measurement(
        self, conn: sqlite3.Connection, data: dict[str, Any]
    ) -> tuple[dict[str, Any], list[int]]:
        payload = self._measurement_from_payload(data)
        for asset_key in ("asset_id", "asset_a_id", "asset_b_id"):
            aid = payload.get(asset_key)
            if aid and not conn.execute("SELECT 1 FROM assets WHERE asset_id=?", (aid,)).fetchone():
                raise NotFoundError("砝码", aid)

        number = payload["measurement_no"]
        old_versions = conn.execute(
            "SELECT id, version, is_current FROM measurements WHERE measurement_no=? ORDER BY version",
            (number,),
        ).fetchall()
        if payload["version"] is not None:
            try:
                version = int(payload["version"])
            except (TypeError, ValueError) as exc:
                raise ServiceError("version 必须是整数") from exc
            if version <= 0:
                raise ServiceError("version 必须是正整数")
            if any(row["version"] == version for row in old_versions):
                raise ConflictError(f"测量 {number} 的版本 {version} 已存在")
        else:
            version = (max((row["version"] for row in old_versions), default=0)) + 1

        now = utc_now()
        cursor = conn.execute(
            """
            INSERT INTO measurements
                (measurement_no, version, kind, asset_id, asset_a_id, asset_b_id,
                 lower_g, upper_g, unit, observed_at, registered_at, note,
                 is_current, is_effective)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1)
            """,
            (
                number, version, payload["kind"], payload["asset_id"],
                payload["asset_a_id"], payload["asset_b_id"],
                payload["lower_g"], payload["upper_g"], payload["unit"],
                payload["observed_at"] or now, now, payload["note"],
            ),
        )
        measurement_id = int(cursor.lastrowid)
        replaced_ids: list[int] = []
        if old_versions:
            # Only the previously current version is directly replaced by this
            # new version.  Older versions keep their original history links.
            current_old_ids = [int(row["id"]) for row in old_versions if row["is_current"]]
            replaced_ids = current_old_ids
            if current_old_ids:
                placeholders = ",".join("?" for _ in current_old_ids)
                conn.execute(
                    f"""
                    UPDATE measurements
                       SET is_current=0, is_effective=0, superseded_by_id=?
                     WHERE id IN ({placeholders})
                    """,
                    (measurement_id, *current_old_ids),
                )
        self._audit(
            conn,
            "measurement-registered",
            "measurement",
            str(measurement_id),
            {
                "measurement_no": number,
                "version": version,
                "kind": payload["kind"],
                "replaced_ids": replaced_ids,
                "bounds_g": [payload["lower_g"], payload["upper_g"]],
            },
        )
        row = conn.execute("SELECT * FROM measurements WHERE id=?", (measurement_id,)).fetchone()
        return dict(row), replaced_ids

    def register_measurement(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.db.transaction() as conn:
            measurement, replaced = self._insert_measurement(conn, data)
            measurement["replaced_ids"] = replaced
        reevaluations = self.reevaluate_all(
            trigger=f"measurement-registered:{measurement['id']}"
        )
        measurement["reevaluated_states"] = reevaluations
        return measurement

    def list_measurements(
        self, measurement_no: str | None = None, *, current_only: bool = False
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM measurements"
        clauses: list[str] = []
        params: list[Any] = []
        if measurement_no:
            clauses.append("measurement_no=?")
            params.append(measurement_no)
        if current_only:
            clauses.append("is_current=1")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY measurement_no, version DESC, id"
        with self.db.connect() as conn:
            rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
        for row in rows:
            row["is_current"] = bool(row["is_current"])
            row["is_effective"] = bool(row["is_effective"])
        return rows

    def get_measurement(self, measurement_id: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM measurements WHERE id=?", (measurement_id,)).fetchone()
        if not row:
            raise NotFoundError("测量", measurement_id)
        result = dict(row)
        result["is_current"] = bool(result["is_current"])
        result["is_effective"] = bool(result["is_effective"])
        return result

    def measurement_history(self, measurement_no: str) -> list[dict[str, Any]]:
        rows = self.list_measurements(measurement_no)
        if not rows:
            raise NotFoundError("测量编号", measurement_no)
        return rows

    # ---------------------------------------------------------- calibration

    def record_calibration_event(self, data: dict[str, Any]) -> dict[str, Any]:
        asset_id = data.get("asset_id")
        event_type = data.get("event_type")
        if not asset_id:
            raise ServiceError("asset_id 不能为空")
        if event_type not in ("expired", "recalibrated", "corrected", "recalled"):
            raise ServiceError("event_type 必须是 expired、recalibrated、corrected 或 recalled")
        asset = self.get_asset(str(asset_id))
        occurred_at = data.get("occurred_at") or utc_now()
        due_date = data.get("due_date")
        note = data.get("note")
        embedded_measurement = data.get("measurement")
        event_id: int | None = None
        affected_measurement_ids: list[int] = []
        new_measurement: dict[str, Any] | None = None

        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO calibration_events
                    (asset_id, event_type, occurred_at, registered_at, due_date,
                     measurement_id, note)
                VALUES (?, ?, ?, ?, ?, NULL, ?)
                """,
                (str(asset_id), event_type, occurred_at, utc_now(), due_date, note),
            )
            event_id = int(cursor.lastrowid)

            if event_type in ("expired", "recalled"):
                new_state = "expired" if event_type == "expired" else "recalled"
                conn.execute(
                    "UPDATE assets SET calibration_state=?, calibration_due_date=COALESCE(?, calibration_due_date), updated_at=? WHERE asset_id=?",
                    (new_state, due_date, utc_now(), str(asset_id)),
                )
                affected = conn.execute(
                    """
                    SELECT id FROM measurements
                     WHERE is_current=1 AND is_effective=1
                       AND (asset_id=? OR asset_a_id=? OR asset_b_id=?)
                    """,
                    (str(asset_id), str(asset_id), str(asset_id)),
                ).fetchall()
                affected_measurement_ids = [int(row["id"]) for row in affected]
                if affected_measurement_ids:
                    conn.execute(
                        f"""
                        UPDATE measurements SET is_effective=0
                         WHERE id IN ({','.join('?' for _ in affected_measurement_ids)})
                        """,
                        affected_measurement_ids,
                    )
            elif event_type == "recalibrated":
                conn.execute(
                    "UPDATE assets SET calibration_state='valid', calibration_due_date=COALESCE(?, calibration_due_date), updated_at=? WHERE asset_id=?",
                    (due_date, utc_now(), str(asset_id)),
                )
                if embedded_measurement:
                    payload = dict(embedded_measurement)
                    payload.setdefault("observed_at", occurred_at)
                    new_measurement, _ = self._insert_measurement(conn, payload)
                    conn.execute(
                        "UPDATE calibration_events SET measurement_id=? WHERE id=?",
                        (new_measurement["id"], event_id),
                    )
            elif event_type == "corrected":
                if embedded_measurement:
                    payload = dict(embedded_measurement)
                    payload.setdefault("observed_at", occurred_at)
                    new_measurement, _ = self._insert_measurement(conn, payload)
                    conn.execute(
                        "UPDATE calibration_events SET measurement_id=? WHERE id=?",
                        (new_measurement["id"], event_id),
                    )
                    conn.execute(
                        "UPDATE assets SET calibration_state='valid', updated_at=? WHERE asset_id=?",
                        (utc_now(), str(asset_id)),
                    )
                else:
                    conn.execute(
                        "UPDATE assets SET calibration_state='corrected', updated_at=? WHERE asset_id=?",
                        (utc_now(), str(asset_id)),
                    )

            self._audit(
                conn,
                f"calibration-{event_type}",
                "asset",
                str(asset_id),
                {
                    "event_id": event_id,
                    "due_date": due_date,
                    "affected_measurement_ids": affected_measurement_ids,
                    "new_measurement_id": new_measurement and new_measurement["id"],
                    "note": note,
                },
            )

        reevaluations = self.reevaluate_all(
            trigger=f"calibration-{event_type}:{event_id}"
        )
        return {
            "event_id": event_id,
            "asset": self.get_asset(str(asset_id)),
            "affected_measurement_ids": affected_measurement_ids,
            "new_measurement": new_measurement,
            "reevaluated_states": reevaluations,
        }

    def list_calibration_events(self, asset_id: str | None = None) -> list[dict[str, Any]]:
        sql = """
            SELECT ce.*, a.label AS asset_label
              FROM calibration_events ce JOIN assets a ON a.asset_id=ce.asset_id
        """
        params: list[Any] = []
        if asset_id:
            sql += " WHERE ce.asset_id=?"
            params.append(asset_id)
        sql += " ORDER BY ce.id DESC"
        with self.db.connect() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------- combinations

    def _active_holders(
        self, conn: sqlite3.Connection, asset_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        if not asset_ids:
            return {}
        placeholders = ",".join("?" for _ in asset_ids)
        rows = conn.execute(
            f"""
            SELECT il.asset_id, il.id AS issue_line_id, il.class_id,
                   c.name AS class_name, il.issued_at
              FROM issue_lines il JOIN classes c ON c.id=il.class_id
             WHERE il.returned_at IS NULL AND il.asset_id IN ({placeholders})
            """,
            list(asset_ids),
        ).fetchall()
        return {row["asset_id"]: dict(row) for row in rows}

    def _serialize_combination(
        self, conn: sqlite3.Connection, row: sqlite3.Row | dict[str, Any]
    ) -> dict[str, Any]:
        combo = dict(row)
        items = [
            dict(item)
            for item in conn.execute(
                """
                SELECT ci.position, ci.asset_id, a.label, a.calibration_state,
                       a.calibration_due_date
                  FROM combination_items ci JOIN assets a ON a.asset_id=ci.asset_id
                 WHERE ci.combination_id=? ORDER BY ci.position
                """,
                (combo["id"],),
            ).fetchall()
        ]
        holders = self._active_holders(conn, [item["asset_id"] for item in items])
        inventory = {
            "held_by_class": [],
            "available": [],
            "held_by_other": [],
        }
        for item in items:
            holder = holders.get(item["asset_id"])
            if not holder:
                inventory["available"].append(item["asset_id"])
            elif holder["class_id"] == combo["class_id"]:
                inventory["held_by_class"].append(
                    {"asset_id": item["asset_id"], "issue_line_id": holder["issue_line_id"]}
                )
            else:
                inventory["held_by_other"].append(
                    {
                        "asset_id": item["asset_id"],
                        "class_id": holder["class_id"],
                        "class_name": holder["class_name"],
                        "issue_line_id": holder["issue_line_id"],
                    }
                )
        latest_eval_row = conn.execute(
            "SELECT * FROM state_evaluations WHERE combination_id=? ORDER BY id DESC LIMIT 1",
            (combo["id"],),
        ).fetchone()
        latest_evaluation = dict(latest_eval_row) if latest_eval_row else None
        if latest_evaluation:
            latest_evaluation["details"] = json.loads(latest_evaluation.pop("details_json"))
        combo["items"] = items
        combo["basis"] = json.loads(combo.pop("basis_snapshot")) if combo.get("basis_snapshot") else None
        combo["last_result"] = json.loads(combo.pop("last_result_json")) if combo.get("last_result_json") else None
        combo["latest_evaluation"] = latest_evaluation
        combo["inventory"] = inventory
        evidence_continuable = (
            combo["status"] == "issued"
            and latest_evaluation is not None
            and bool(latest_evaluation["ok"])
        )
        combo["continuable"] = evidence_continuable
        combo["physically_ready"] = not inventory["held_by_other"]
        combo["can_execute_now"] = evidence_continuable and combo["physically_ready"]
        return combo

    def get_combination(self, combination_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM combinations WHERE id=?", (combination_id,)).fetchone()
            if not row:
                raise NotFoundError("配组", combination_id)
            return self._serialize_combination(conn, row)

    def list_combinations(
        self,
        class_id: str | None = None,
        *,
        status: str | None = None,
        continuable: bool | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM combinations"
        clauses: list[str] = []
        params: list[Any] = []
        if class_id:
            self.get_class(class_id)
            clauses.append("class_id=?")
            params.append(class_id)
        if status:
            if status not in ("issued", "suspended", "revoked"):
                raise ServiceError("status 必须是 issued、suspended 或 revoked")
            clauses.append("status=?")
            params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            result = [self._serialize_combination(conn, row) for row in rows]
        if continuable is not None:
            result = [item for item in result if item["continuable"] == continuable]
        return result

    def list_current_states(
        self,
        class_id: str | None = None,
        *,
        continuable: bool = True,
        require_physical: bool = False,
    ) -> list[dict[str, Any]]:
        states = self.list_combinations(class_id=class_id)
        if continuable:
            states = [state for state in states if state["continuable"]]
        if require_physical:
            states = [state for state in states if state["physically_ready"]]
        return states

    def create_combination(
        self,
        class_id: str,
        project_id: str,
        asset_ids: Sequence[str],
        *,
        combination_id: str | None = None,
        code: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        self.get_class(class_id)
        project = self.get_project(project_id)
        if project["class_id"] != class_id:
            raise ServiceError("课题不属于指定班级")
        ids = [str(asset_id).strip() for asset_id in asset_ids]
        if not ids:
            raise ServiceError("配组至少需要一块砝码")
        if len(ids) != len(set(ids)):
            raise ServiceError("同一个配重状态内不能重复使用同一块实体砝码")

        with self.db.transaction() as conn:
            asset_rows = conn.execute("SELECT * FROM assets ORDER BY asset_id").fetchall()
            asset_by_id = {row["asset_id"]: row for row in asset_rows}
            missing = [asset_id for asset_id in ids if asset_id not in asset_by_id]
            if missing:
                raise NotFoundError("砝码", ", ".join(missing))

            holders = self._active_holders(conn, ids)
            blocked = []
            for asset_id in ids:
                holder = holders.get(asset_id)
                if holder and holder["class_id"] != class_id:
                    blocked.append(
                        {
                            "asset_id": asset_id,
                            "holder_class_id": holder["class_id"],
                            "holder_class_name": holder["class_name"],
                        }
                    )
            if blocked:
                raise ConflictError(
                    "重新配组只能使用本班手上的实物或当前确实可领取的实体；下列砝码正由其他班级持有",
                    code="assets-held-by-other-class",
                    details={"blocked_assets": blocked},
                )

            measurements = conn.execute(
                """
                SELECT * FROM measurements
                 WHERE is_current=1 AND is_effective=1
                 ORDER BY id
                """
            ).fetchall()
            outcome = evaluate_selection(
                selected_asset_ids=ids,
                project_min_g=project["min_mass_g"],
                project_max_g=project["max_mass_g"],
                measurements=measurements,
                assets=asset_rows,
            )
            if not outcome.ok:
                # No combination row is created: the class cannot sign it.
                raise ServiceError(
                    outcome.details.get("message") or "配组不能通过量程保证",
                    status=422,
                    code=outcome.reason or "combination-not-guaranteed",
                    details=outcome.details,
                )

            cid = combination_id or _new_id("SET")
            ccode = code or cid
            if conn.execute("SELECT 1 FROM combinations WHERE id=?", (cid,)).fetchone():
                raise ConflictError(f"配组编号已存在: {cid}")
            if conn.execute("SELECT 1 FROM combinations WHERE code=?", (ccode,)).fetchone():
                raise ConflictError(f"配组代码已存在: {ccode}")

            now = utc_now()
            basis = {
                "schema": "weight-combination-basis/v1",
                "issued_at": now,
                "class_id": class_id,
                "project": {
                    "id": project["id"],
                    "code": project["code"],
                    "name": project["name"],
                    "min_mass_g": project["min_mass_g"],
                    "max_mass_g": project["max_mass_g"],
                },
                "selected_assets": ids,
                "measurements": [dict(row) for row in measurements],
                "evaluation": outcome.details,
                "note": note,
            }
            result_payload = {**outcome.details, "ok": True, "reason": None}
            conn.execute(
                """
                INSERT INTO combinations
                    (id, code, class_id, project_id, status, created_at, issued_at,
                     basis_snapshot, last_evaluated_at, last_result_json, suspension_reason)
                VALUES (?, ?, ?, ?, 'issued', ?, ?, ?, ?, ?, NULL)
                """,
                (cid, ccode, class_id, project_id, now, now, _json_dumps(basis), now,
                 _json_dumps(result_payload)),
            )
            for position, asset_id in enumerate(ids, start=1):
                conn.execute(
                    "INSERT INTO combination_items (combination_id, position, asset_id) VALUES (?, ?, ?)",
                    (cid, position, asset_id),
                )
            conn.execute(
                """
                INSERT INTO state_evaluations
                    (combination_id, evaluated_at, trigger, ok, measurement_feasible,
                     min_total_g, max_total_g, project_min_g, project_max_g,
                     calibration_ok, reason, details_json)
                VALUES (?, ?, 'issuance', 1, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (cid, now, int(outcome.measurement_feasible), outcome.min_total_g,
                 outcome.max_total_g, project["min_mass_g"], project["max_mass_g"],
                 int(outcome.calibration_ok), outcome.to_json()),
            )
            self._audit(
                conn,
                "combination-issued",
                "combination",
                cid,
                {
                    "code": ccode,
                    "class_id": class_id,
                    "project_id": project_id,
                    "asset_ids": ids,
                    "total_range_g": [outcome.min_total_g, outcome.max_total_g],
                    "basis_measurement_ids": [row["id"] for row in measurements],
                },
            )
        return self.get_combination(cid)

    def _evaluate_combination(
        self, conn: sqlite3.Connection, combo_row: sqlite3.Row, trigger: str
    ) -> dict[str, Any]:
        cid = combo_row["id"]
        project = conn.execute(
            "SELECT * FROM projects WHERE id=?", (combo_row["project_id"],)
        ).fetchone()
        item_rows = conn.execute(
            "SELECT asset_id FROM combination_items WHERE combination_id=? ORDER BY position",
            (cid,),
        ).fetchall()
        selected_ids = [row["asset_id"] for row in item_rows]
        asset_rows = conn.execute("SELECT * FROM assets ORDER BY asset_id").fetchall()
        measurements = conn.execute(
            """
            SELECT * FROM measurements
             WHERE is_current=1 AND is_effective=1
             ORDER BY id
            """
        ).fetchall()
        outcome = evaluate_selection(
            selected_asset_ids=selected_ids,
            project_min_g=project["min_mass_g"],
            project_max_g=project["max_mass_g"],
            measurements=measurements,
            assets=asset_rows,
        )
        now = utc_now()
        status = "issued" if outcome.ok else "suspended"
        result_payload = {**outcome.details, "ok": outcome.ok, "reason": outcome.reason}
        conn.execute(
            """
            UPDATE combinations
               SET status=?, last_evaluated_at=?, last_result_json=?, suspension_reason=?
             WHERE id=?
            """,
            (status, now, _json_dumps(result_payload), outcome.reason, cid),
        )
        cursor = conn.execute(
            """
            INSERT INTO state_evaluations
                (combination_id, evaluated_at, trigger, ok, measurement_feasible,
                 min_total_g, max_total_g, project_min_g, project_max_g,
                 calibration_ok, reason, details_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cid, now, trigger, int(outcome.ok), int(outcome.measurement_feasible),
             outcome.min_total_g, outcome.max_total_g,
             project["min_mass_g"], project["max_mass_g"], int(outcome.calibration_ok),
             outcome.reason, outcome.to_json()),
        )
        self._audit(
            conn,
            "state-evaluated",
            "combination",
            cid,
            {
                "trigger": trigger,
                "ok": outcome.ok,
                "status": status,
                "reason": outcome.reason,
                "evaluation_id": cursor.lastrowid,
                "min_total_g": outcome.min_total_g,
                "max_total_g": outcome.max_total_g,
            },
        )
        return {
            "combination_id": cid,
            "code": combo_row["code"],
            "status": status,
            "continuable": outcome.ok,
            "reason": outcome.reason,
            "min_total_g": outcome.min_total_g,
            "max_total_g": outcome.max_total_g,
            "details": outcome.details,
        }

    def reevaluate_all(self, trigger: str = "manual-reevaluation") -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            combos = conn.execute(
                "SELECT * FROM combinations WHERE status != 'revoked' ORDER BY created_at, id"
            ).fetchall()
            return [self._evaluate_combination(conn, combo, trigger) for combo in combos]

    def reevaluate_combination(self, combination_id: str) -> dict[str, Any]:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM combinations WHERE id=?", (combination_id,)).fetchone()
            if not row:
                raise NotFoundError("配组", combination_id)
            summary = self._evaluate_combination(conn, row, "manual-reevaluation")
        return {"evaluation": summary, "combination": self.get_combination(combination_id)}

    def list_state_evaluations(self, combination_id: str) -> list[dict[str, Any]]:
        self.get_combination(combination_id)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM state_evaluations WHERE combination_id=? ORDER BY id DESC",
                (combination_id,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["ok"] = bool(item["ok"])
            item["measurement_feasible"] = bool(item["measurement_feasible"])
            item["calibration_ok"] = bool(item["calibration_ok"])
            item["details"] = json.loads(item.pop("details_json"))
            result.append(item)
        return result

    # ------------------------------------------------------------- issue/return

    def register_issue(self, data: dict[str, Any]) -> dict[str, Any]:
        class_id = data.get("class_id")
        asset_ids = [str(x) for x in data.get("asset_ids", [])]
        if not class_id:
            raise ServiceError("class_id 不能为空")
        self.get_class(str(class_id))
        if not asset_ids:
            raise ServiceError("asset_ids 至少包含一块砝码")
        if len(asset_ids) != len(set(asset_ids)):
            raise ServiceError("一次发放中不能重复登记同一实体")
        combination_id = data.get("combination_id")
        occurred_at = data.get("occurred_at") or utc_now()
        note = data.get("note")
        batch_id = data.get("issue_id") or _new_id("ISS")

        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM issue_batches WHERE id=?", (batch_id,)).fetchone():
                raise ConflictError(f"发放批次编号已存在: {batch_id}")
            for aid in asset_ids:
                if not conn.execute("SELECT 1 FROM assets WHERE asset_id=?", (aid,)).fetchone():
                    raise NotFoundError("砝码", aid)
            if combination_id:
                combo = conn.execute(
                    "SELECT * FROM combinations WHERE id=?", (combination_id,)
                ).fetchone()
                if not combo:
                    raise NotFoundError("配组", combination_id)
                if combo["class_id"] != class_id:
                    raise ServiceError("配组不属于该班级", status=403, code="forbidden")
                selected = {
                    row["asset_id"]
                    for row in conn.execute(
                        "SELECT asset_id FROM combination_items WHERE combination_id=?",
                        (combination_id,),
                    ).fetchall()
                }
                unrelated = [aid for aid in asset_ids if aid not in selected]
                if unrelated:
                    raise ServiceError(
                        "指定配组发放时，发放实体必须属于该配组；同班轮换请使用无 combination_id 的班级发放",
                        details={"unrelated_asset_ids": unrelated},
                    )

            holders = self._active_holders(conn, asset_ids)
            conflicts = []
            for aid in asset_ids:
                holder = holders.get(aid)
                if holder:
                    conflicts.append(
                        {
                            "asset_id": aid,
                            "issue_line_id": holder["issue_line_id"],
                            "class_id": holder["class_id"],
                            "class_name": holder["class_name"],
                        }
                    )
            if conflicts:
                raise ConflictError(
                    "砝码存在未归还的实发记录，不同班级不能同时取走同一实体",
                    code="asset-already-issued",
                    details={"open_issues": conflicts},
                )

            conn.execute(
                """
                INSERT INTO issue_batches (id, class_id, combination_id, occurred_at, registered_at, note)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (batch_id, str(class_id), combination_id, occurred_at, utc_now(), note),
            )
            line_ids: list[int] = []
            for aid in asset_ids:
                cursor = conn.execute(
                    """
                    INSERT INTO issue_lines
                        (batch_id, asset_id, class_id, issued_at, returned_at, return_item_id, note)
                    VALUES (?, ?, ?, ?, NULL, NULL, ?)
                    """,
                    (batch_id, aid, str(class_id), occurred_at, note),
                )
                line_ids.append(int(cursor.lastrowid))
            self._audit(
                conn,
                "physical-issued",
                "issue-batch",
                batch_id,
                {"class_id": class_id, "combination_id": combination_id,
                 "asset_ids": asset_ids, "issue_line_ids": line_ids, "occurred_at": occurred_at},
            )
        return self.get_issue_batch(batch_id)

    def register_return(self, data: dict[str, Any]) -> dict[str, Any]:
        class_id = data.get("class_id")
        if not class_id:
            raise ServiceError("class_id 不能为空")
        self.get_class(str(class_id))
        occurred_at = data.get("occurred_at") or utc_now()
        note = data.get("note")
        return_batch_id = data.get("return_id") or _new_id("RET")

        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM return_batches WHERE id=?", (return_batch_id,)).fetchone():
                raise ConflictError(f"归还批次编号已存在: {return_batch_id}")

            line_rows: list[sqlite3.Row] = []
            if data.get("batch_id"):
                line_rows = conn.execute(
                    """
                    SELECT * FROM issue_lines
                     WHERE batch_id=? AND class_id=? AND returned_at IS NULL
                     ORDER BY id
                    """,
                    (data["batch_id"], str(class_id)),
                ).fetchall()
            elif data.get("issue_line_ids"):
                ids = [int(x) for x in data["issue_line_ids"]]
                placeholders = ",".join("?" for _ in ids)
                line_rows = conn.execute(
                    f"""
                    SELECT * FROM issue_lines
                     WHERE id IN ({placeholders}) AND class_id=? AND returned_at IS NULL
                     ORDER BY id
                    """,
                    (*ids, str(class_id)),
                ).fetchall()
            elif data.get("asset_ids"):
                asset_ids = [str(x) for x in data["asset_ids"]]
                placeholders = ",".join("?" for _ in asset_ids)
                line_rows = conn.execute(
                    f"""
                    SELECT * FROM issue_lines
                     WHERE asset_id IN ({placeholders}) AND class_id=? AND returned_at IS NULL
                     ORDER BY id
                    """,
                    (*asset_ids, str(class_id)),
                ).fetchall()
            elif data.get("all_open"):
                line_rows = conn.execute(
                    "SELECT * FROM issue_lines WHERE class_id=? AND returned_at IS NULL ORDER BY id",
                    (str(class_id),),
                ).fetchall()
            else:
                raise ServiceError(
                    "归还请求需要 batch_id、issue_line_ids、asset_ids 或 all_open=true 之一"
                )

            if not line_rows:
                raise ServiceError("没有找到该班级当前未归还的发放记录")
            found_ids = {row["id"] for row in line_rows}
            if data.get("issue_line_ids"):
                requested = {int(x) for x in data["issue_line_ids"]}
                missing = requested - found_ids
                if missing:
                    raise ServiceError(f"部分发放记录不属于该班级或已归还: {sorted(missing)}")

            conn.execute(
                "INSERT INTO return_batches (id, class_id, occurred_at, registered_at, note) VALUES (?, ?, ?, ?, ?)",
                (return_batch_id, str(class_id), occurred_at, utc_now(), note),
            )
            return_items = []
            for line in line_rows:
                cursor = conn.execute(
                    """
                    INSERT INTO return_items
                        (return_batch_id, issue_line_id, asset_id, class_id, returned_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (return_batch_id, line["id"], line["asset_id"], str(class_id), occurred_at),
                )
                return_item_id = int(cursor.lastrowid)
                conn.execute(
                    "UPDATE issue_lines SET returned_at=?, return_item_id=? WHERE id=?",
                    (occurred_at, return_item_id, line["id"]),
                )
                return_items.append(
                    {"return_item_id": return_item_id, "issue_line_id": line["id"],
                     "asset_id": line["asset_id"], "returned_at": occurred_at}
                )
            self._audit(
                conn,
                "physical-returned",
                "return-batch",
                return_batch_id,
                {"class_id": class_id, "items": return_items, "occurred_at": occurred_at},
            )
        return self.get_return_batch(return_batch_id)

    def _serialize_issue_batch(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        batch = dict(row)
        lines = [dict(line) for line in conn.execute(
            "SELECT * FROM issue_lines WHERE batch_id=? ORDER BY id", (batch["id"],)
        ).fetchall()]
        batch["lines"] = lines
        return batch

    def get_issue_batch(self, batch_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM issue_batches WHERE id=?", (batch_id,)).fetchone()
            if not row:
                raise NotFoundError("发放批次", batch_id)
            return self._serialize_issue_batch(conn, row)

    def list_issue_batches(self, class_id: str | None = None, *, active_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM issue_batches"
        clauses: list[str] = []
        params: list[Any] = []
        if class_id:
            clauses.append("class_id=?")
            params.append(class_id)
        if active_only:
            clauses.append(
                "EXISTS (SELECT 1 FROM issue_lines il WHERE il.batch_id=issue_batches.id AND il.returned_at IS NULL)"
            )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY registered_at DESC, id DESC"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._serialize_issue_batch(conn, row) for row in rows]

    def get_return_batch(self, return_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM return_batches WHERE id=?", (return_id,)).fetchone()
            if not row:
                raise NotFoundError("归还批次", return_id)
            result = dict(row)
            result["items"] = [dict(item) for item in conn.execute(
                "SELECT * FROM return_items WHERE return_batch_id=? ORDER BY id", (return_id,)
            ).fetchall()]
            return result

    def list_return_batches(self, class_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM return_batches"
        params: list[Any] = []
        if class_id:
            sql += " WHERE class_id=?"
            params.append(class_id)
        sql += " ORDER BY registered_at DESC, id DESC"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self.get_return_batch(dict(row)["id"]) for row in rows]

    # ------------------------------------------------------------- dry run

    def evaluate_request(self, data: dict[str, Any]) -> dict[str, Any]:
        class_id = data.get("class_id")
        project_id = data.get("project_id")
        asset_ids = data.get("asset_ids") or []
        if not project_id or not asset_ids:
            raise ServiceError("project_id 和 asset_ids 不能为空")
        project = self.get_project(project_id)
        if class_id:
            self.get_class(str(class_id))
            if project["class_id"] != class_id:
                raise ServiceError("课题不属于指定班级")
        with self.db.connect() as conn:
            asset_rows = conn.execute("SELECT * FROM assets ORDER BY asset_id").fetchall()
            measurements = conn.execute(
                "SELECT * FROM measurements WHERE is_current=1 AND is_effective=1 ORDER BY id"
            ).fetchall()
            outcome = evaluate_selection(
                selected_asset_ids=[str(x) for x in asset_ids],
                project_min_g=project["min_mass_g"],
                project_max_g=project["max_mass_g"],
                measurements=measurements,
                assets=asset_rows,
            )
        return {"ok": outcome.ok, "reason": outcome.reason, "details": outcome.details}

    def suggest_combinations(self, data: dict[str, Any]) -> dict[str, Any]:
        """Enumerate small valid subsets from the class's current usable pool.

        Suggestions are ordinary candidates; the caller still signs one through
        ``create_combination``, which re-checks the pool and evidence inside a
        write transaction.
        """
        from itertools import combinations

        class_id = data.get("class_id")
        project_id = data.get("project_id")
        if not class_id or not project_id:
            raise ServiceError("class_id 和 project_id 不能为空")
        self.get_class(str(class_id))
        project = self.get_project(str(project_id))
        if project["class_id"] != class_id:
            raise ServiceError("课题不属于指定班级")

        try:
            max_assets = int(data.get("max_assets", 4))
            limit = int(data.get("limit", 5))
        except (TypeError, ValueError) as exc:
            raise ServiceError("max_assets 和 limit 必须是整数") from exc
        max_assets = max(1, min(max_assets, 8))
        limit = max(1, min(limit, 20))

        pool = self.reconfigurable_pool(str(class_id))
        usable = {
            asset["asset_id"]: asset
            for asset in pool
            if asset["pool_status"] in ("held_by_class", "available")
        }
        requested = data.get("asset_ids")
        if requested:
            candidate_ids: list[str] = []
            blocked: list[dict[str, str]] = []
            for raw_id in requested:
                aid = str(raw_id)
                if aid in candidate_ids:
                    continue
                if aid not in usable:
                    asset = next((item for item in pool if item["asset_id"] == aid), None)
                    blocked.append({
                        "asset_id": aid,
                        "pool_status": asset.get("pool_status", "unknown") if asset else "missing",
                    })
                else:
                    candidate_ids.append(aid)
            if blocked:
                raise ConflictError(
                    "候选实体不在本班当前可用池中",
                    code="candidate-not-reconfigurable",
                    details={"blocked_assets": blocked},
                )
        else:
            candidate_ids = [asset["asset_id"] for asset in pool if asset["asset_id"] in usable]

        with self.db.connect() as conn:
            asset_rows = conn.execute("SELECT * FROM assets ORDER BY asset_id").fetchall()
            measurements = conn.execute(
                "SELECT * FROM measurements WHERE is_current=1 AND is_effective=1 ORDER BY id"
            ).fetchall()

        suggestions: list[dict[str, Any]] = []
        examined = 0
        for size in range(1, min(max_assets, len(candidate_ids)) + 1):
            for subset in combinations(candidate_ids, size):
                examined += 1
                outcome = evaluate_selection(
                    selected_asset_ids=list(subset),
                    project_min_g=project["min_mass_g"],
                    project_max_g=project["max_mass_g"],
                    measurements=measurements,
                    assets=asset_rows,
                )
                if not outcome.ok:
                    continue
                suggestions.append({
                    "asset_ids": list(subset),
                    "asset_details": [
                        {
                            "asset_id": aid,
                            "pool_status": usable[aid]["pool_status"],
                            "calibration_state": usable[aid]["calibration_state"],
                        }
                        for aid in subset
                    ],
                    "min_total_g": outcome.min_total_g,
                    "max_total_g": outcome.max_total_g,
                    "reason": outcome.reason,
                    "details": outcome.details,
                })
                if len(suggestions) >= limit:
                    return {
                        "class_id": class_id,
                        "project_id": project_id,
                        "project_range_g": [project["min_mass_g"], project["max_mass_g"]],
                        "examined_subsets": examined,
                        "returned": len(suggestions),
                        "suggestions": suggestions,
                        "note": "建议不会自动签发；选择后调用 POST /api/combinations。",
                    }

        return {
            "class_id": class_id,
            "project_id": project_id,
            "project_range_g": [project["min_mass_g"], project["max_mass_g"]],
            "examined_subsets": examined,
            "returned": len(suggestions),
            "suggestions": suggestions,
            "note": "当前可用池中没有满足全部有效测量保证的子集；请补充测量、归还/领取实体或调整课题区间。",
        }
