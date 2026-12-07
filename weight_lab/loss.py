"""Loss tracing for cross-campus borrowed weights.

This mixin extends :class:`LabService` with the lost-property workflow:

* a keeper registers one loss case for a picked-up reservation at/after its
  end minute, partitioning the original pickup manifest into the actually
  returned entities (which stay at the use campus and re-enter circulation
  immediately) and the non-empty lost group;
* every lost entity keeps an open ``loss_items`` record bound to the original
  reservation and borrowing class; while open it is blocked from planning,
  loading and pickup;
* each finding campus registers one ``found_reports`` record per independently
  kept blurred-label item with one or more candidates, each identifying an
  open loss by reservation + entity;
* a deterministic maximum-bipartite-matching analysis over *all currently
  active reports and still-open candidates* determines the forced claims:
  a report may only be confirmed to the single loss it is assigned to in
  every maximum-cardinality allocation;
* confirming re-judges the clues inside the same write transaction, settles
  the loss, and writes a ``recovered`` location event at the finding campus
  so the identified entity rejoins that campus's turnover stock at the
  current minute.

All state lives in SQLite and every mutation is serialized by the
``BEGIN IMMEDIATE`` write lock, so concurrent HTTP requests linearize and
duplicate confirmations can neither double-settle nor double-enter stock.
"""

from __future__ import annotations

import uuid
from typing import Any, Sequence

from .errors import ConflictError, NotFoundError, ServiceError
from .evaluation import utc_now


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


def _json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------------------
# Deterministic maximum-matching analysis
# ---------------------------------------------------------------------------

def _max_matching_size(
    left_ids: Sequence[str],
    adjacency: dict[str, list[int]],
) -> int:
    """Kuhn augmenting-path maximum bipartite matching (deterministic order)."""
    match_right: dict[int, str] = {}

    def augment(left: str, seen: set[int]) -> bool:
        for right in adjacency.get(left, ()):  # caller sorts candidate ids
            if right in seen:
                continue
            seen.add(right)
            owner = match_right.get(right)
            if owner is None or augment(owner, seen):
                match_right[right] = left
                return True
        return False

    for left in sorted(left_ids):
        augment(left, set())
    return len(match_right)


def analyze_report_matching(
    report_edges: Sequence[tuple[str, Sequence[int]]],
) -> dict[str, Any]:
    """Find reports whose assigned loss is invariant across all max matchings.

    A candidate edge ``(report r, loss l)`` is forced exactly when deleting
    that edge lowers the maximum matching cardinality by one: then every
    maximum-cardinality allocation uses it, i.e. *every* best allocation
    assigns report ``r`` to loss ``l``.
    """
    adjacency: dict[str, list[int]] = {
        report_id: sorted(set(item_ids))
        for report_id, item_ids in report_edges
        if item_ids
    }
    left_ids = sorted(adjacency)
    max_size = _max_matching_size(left_ids, adjacency)

    forced_by_report: dict[str, int] = {}
    forced_pairs: set[tuple[str, int]] = set()
    for report_id in left_ids:
        for loss_item_id in adjacency[report_id]:
            reduced = {
                rid: [
                    item
                    for item in items
                    if not (rid == report_id and item == loss_item_id)
                ]
                for rid, items in adjacency.items()
            }
            without_edge = _max_matching_size(left_ids, reduced)
            if without_edge == max_size - 1:
                forced_by_report[report_id] = loss_item_id
                forced_pairs.add((report_id, loss_item_id))

    return {
        "max_matching_size": max_size,
        "forced_by_report": forced_by_report,
        "forced_pairs": forced_pairs,
        "adjacency": adjacency,
    }


# ---------------------------------------------------------------------------
# Service mixin
# ---------------------------------------------------------------------------

class LossMixin:
    # ------------------------------------------------------------- helpers

    @staticmethod
    def _asset_group(data: dict[str, Any], keys: Sequence[str]) -> list[str]:
        raw: Any = None
        for key in keys:
            if key in data and data[key] is not None:
                raw = data[key]
                break
        if raw is None:
            return []
        if isinstance(raw, (str, int)):
            raw = [raw]
        if not isinstance(raw, (list, tuple)):
            raise ServiceError(
                f"{'/'.join(keys)} 必须是实体编号数组", status=400, code="bad_request"
            )
        result: list[str] = []
        for value in raw:
            if isinstance(value, bool):
                raise ServiceError("实体编号必须是字符串", status=400, code="bad_request")
            aid = str(value).strip()
            if aid and aid not in result:
                result.append(aid)
        return result

    def _campus_name(self, conn: Any, campus_id: str | None) -> str | None:
        if not campus_id:
            return None
        row = conn.execute("SELECT name FROM campuses WHERE id=?", (campus_id,)).fetchone()
        return row["name"] if row else None

    def _asset_label(self, conn: Any, asset_id: str) -> str | None:
        row = conn.execute("SELECT label FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
        return row["label"] if row else None

    # ------------------------------------------------------- loss cases

    def register_loss_case(self, data: dict[str, Any]) -> dict[str, Any]:
        data = data or {}
        reservation_id = data.get("reservation_id") or data.get("reservation")
        if not reservation_id:
            raise ServiceError("reservation_id（原预约）不能为空", status=400, code="bad_request")
        reservation_id = str(reservation_id).strip()

        returned_ids = self._asset_group(data, (
            "returned_asset_ids", "returned_assets", "returned", "returned_asset_id",
        ))
        lost_ids = self._asset_group(data, (
            "lost_asset_ids", "lost_assets", "lost", "lost_asset_id",
        ))
        if not lost_ids:
            raise ServiceError(
                "遗失组 lost_asset_ids 不能为空：遗失登记必须至少包含一件遗失实体",
                status=400, code="loss-group-empty",
            )
        case_id = str(
            data.get("loss_case_id") or data.get("case_id") or _new_id("LOSS")
        ).strip()
        note = data.get("note")
        guarantee_release: dict[str, Any] = {}

        with self.db.transaction() as conn:
            reservation = conn.execute(
                "SELECT * FROM reservations WHERE id=?", (reservation_id,)
            ).fetchone()
            if reservation is None:
                raise NotFoundError("预约", reservation_id)
            pickup = conn.execute(
                "SELECT * FROM reservation_pickups WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if pickup is None or reservation["status"] != "picked_up":
                raise ConflictError(
                    f"预约 {reservation_id} 当前状态为 {reservation['status']}；"
                    "只有已实际领用（picked_up）的预约才能在结束分钟或之后办理遗失登记",
                    code="loss-registration-requires-pickup",
                    details={"reservation_id": reservation_id,
                             "status": reservation["status"],
                             "has_pickup_record": pickup is not None},
                )
            now_minute = self._clock_minute(conn)
            end_minute = int(reservation["end_minute"])
            if now_minute < end_minute:
                raise ServiceError(
                    f"遗失登记只能在预约结束分钟 {end_minute} 或之后办理"
                    f"（当前时钟 {now_minute}）",
                    status=409, code="loss-before-end",
                    details={"end_minute": end_minute, "clock_minute": now_minute},
                )
            existing = conn.execute(
                "SELECT id FROM loss_cases WHERE reservation_id=?", (reservation_id,)
            ).fetchone()
            if existing is not None:
                raise ConflictError(
                    f"预约 {reservation_id} 已办理遗失登记 {existing['id']}，每单只能登记一次",
                    code="loss-case-exists",
                    details={"reservation_id": reservation_id,
                             "loss_case_id": existing["id"]},
                )
            if conn.execute("SELECT 1 FROM loss_cases WHERE id=?", (case_id,)).fetchone():
                raise ConflictError(f"遗失登记编号已存在: {case_id}",
                                    code="loss-case-exists")

            pickup_ids = [
                row["asset_id"]
                for row in conn.execute(
                    "SELECT asset_id FROM reservation_pickup_items "
                    "WHERE reservation_id=? ORDER BY id",
                    (reservation_id,),
                ).fetchall()
            ]
            pickup_set = set(pickup_ids)
            for aid in [*returned_ids, *lost_ids]:
                if not conn.execute("SELECT 1 FROM assets WHERE asset_id=?", (aid,)).fetchone():
                    raise NotFoundError("砝码", aid)

            returned_set = set(returned_ids)
            lost_set = set(lost_ids)
            overlap = sorted(returned_set & lost_set)
            extra_returned = sorted(returned_set - pickup_set)
            extra_lost = sorted(lost_set - pickup_set)
            missing = sorted(pickup_set - returned_set - lost_set)
            if overlap or extra_returned or extra_lost or missing:
                raise ServiceError(
                    "实际归还组与遗失组必须互不重叠，且两组恰好覆盖原实领清单",
                    status=400, code="loss-partition-mismatch",
                    details={
                        "reservation_id": reservation_id,
                        "pickup_asset_ids": pickup_ids,
                        "returned_asset_ids": returned_ids,
                        "lost_asset_ids": lost_ids,
                        "overlap_asset_ids": overlap,
                        "returned_not_in_pickup": extra_returned,
                        "lost_not_in_pickup": extra_lost,
                        "missing_asset_ids": missing,
                    },
                )

            for aid in lost_ids:
                open_loss = conn.execute(
                    "SELECT id, loss_case_id FROM loss_items "
                    "WHERE asset_id=? AND status='open'",
                    (aid,),
                ).fetchone()
                if open_loss is not None:
                    raise ConflictError(
                        f"砝码 {aid} 已存在未结遗失项（{open_loss['loss_case_id']}），"
                        "不能重复登记遗失",
                        code="asset-has-open-loss",
                        details={"asset_id": aid,
                                 "loss_item_id": open_loss["id"],
                                 "loss_case_id": open_loss["loss_case_id"]},
                    )

            now_ts = utc_now()
            campus_id = reservation["campus_id"]
            class_id = reservation["class_id"]
            conn.execute(
                """
                INSERT INTO loss_cases
                    (id, reservation_id, class_id, campus_id, status,
                     registered_at_minute, registered_at, note)
                VALUES (?, ?, ?, ?, 'open', ?, ?, ?)
                """,
                (case_id, reservation_id, class_id, campus_id,
                 now_minute, now_ts, note),
            )

            # The actually returned subset is received back at the use campus:
            # a 'returned' ledger event releases each entity into normal
            # circulation at the current minute.
            for aid in returned_ids:
                conn.execute(
                    "INSERT INTO loss_case_returned_items (loss_case_id, asset_id) "
                    "VALUES (?, ?)",
                    (case_id, aid),
                )
                conn.execute(
                    """
                    INSERT INTO asset_location_events
                        (asset_id, minute, kind, campus_id, shuttle_id, reservation_id,
                         detail_json, created_at)
                    VALUES (?, ?, 'returned', ?, NULL, ?, ?, ?)
                    """,
                    (aid, now_minute, campus_id, reservation_id,
                     _json_dumps({"loss_case_id": case_id, "partial_return": True,
                                  "returned_at_minute": now_minute}),
                     now_ts),
                )

            # The lost subset keeps an open record bound to the original
            # reservation and borrowing class; a 'lost' ledger event marks
            # the last known campus (the reservation campus).
            for aid in lost_ids:
                cursor = conn.execute(
                    """
                    INSERT INTO loss_items
                        (loss_case_id, reservation_id, class_id, campus_id, asset_id,
                         status, registered_at_minute, registered_at, note)
                    VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?)
                    """,
                    (case_id, reservation_id, class_id, campus_id, aid,
                     now_minute, now_ts, note),
                )
                loss_item_id = int(cursor.lastrowid)
                conn.execute(
                    """
                    INSERT INTO asset_location_events
                        (asset_id, minute, kind, campus_id, shuttle_id, reservation_id,
                         detail_json, created_at)
                    VALUES (?, ?, 'lost', ?, NULL, ?, ?, ?)
                    """,
                    (aid, now_minute, campus_id, reservation_id,
                     _json_dumps({"loss_case_id": case_id,
                                  "loss_item_id": loss_item_id,
                                  "declared_at_minute": now_minute}),
                     now_ts),
                )

            # Guarantee ledger: only the physically handed-back subset is
            # released here (back to the accounts that funded those items at
            # pickup).  The lost subset keeps its locked occupancy until a
            # confirmed recovery.  This runs before the replan so freed quota
            # is available to re-committed orders in the same transaction.
            guarantee_release = self.release_guarantee_for_assets(
                conn, reservation_id, returned_ids,
                minute=now_minute, reason="loss-returned", ref=case_id,
            )

            self._audit(conn, "loss-case-registered", "loss-case", case_id, {
                "reservation_id": reservation_id,
                "class_id": class_id,
                "campus_id": campus_id,
                "clock_minute": now_minute,
                "returned_asset_ids": returned_ids,
                "lost_asset_ids": lost_ids,
                "guarantee_release": guarantee_release,
            })
            summary = self._replan(conn, reason=f"loss-case-registered:{case_id}")

        result = self.get_loss_case(case_id)
        result["replan"] = summary
        result["guarantee_release"] = guarantee_release
        return result

    def _serialize_loss_item(self, conn: Any, row: Any) -> dict[str, Any]:
        item = dict(row)
        item["asset_label"] = self._asset_label(conn, row["asset_id"])
        item["last_known_campus_name"] = self._campus_name(conn, row["campus_id"])
        if row["recovered_campus_id"]:
            item["recovery"] = {
                "report_id": row["recovered_report_id"],
                "campus_id": row["recovered_campus_id"],
                "campus_name": self._campus_name(conn, row["recovered_campus_id"]),
                "at_minute": row["recovered_at_minute"],
                "at": row["recovered_at"],
            }
        else:
            item["recovery"] = None
        return item

    def _serialize_loss_case(self, conn: Any, row: Any) -> dict[str, Any]:
        case = dict(row)
        case["campus_name"] = self._campus_name(conn, row["campus_id"])
        class_row = conn.execute("SELECT name FROM classes WHERE id=?",
                                 (row["class_id"],)).fetchone()
        case["class_name"] = class_row["name"] if class_row else None
        reservation = conn.execute(
            "SELECT status FROM reservations WHERE id=?", (row["reservation_id"],)
        ).fetchone()
        case["reservation_status"] = reservation["status"] if reservation else None

        returned_rows = conn.execute(
            """
            SELECT lcri.asset_id, a.label AS asset_label
              FROM loss_case_returned_items lcri
              JOIN assets a ON a.asset_id = lcri.asset_id
             WHERE lcri.loss_case_id=? ORDER BY lcri.id
            """,
            (row["id"],),
        ).fetchall()
        case["returned_items"] = [dict(r) for r in returned_rows]
        case["returned_asset_ids"] = [r["asset_id"] for r in returned_rows]

        item_rows = conn.execute(
            "SELECT * FROM loss_items WHERE loss_case_id=? ORDER BY id",
            (row["id"],),
        ).fetchall()
        case["items"] = [self._serialize_loss_item(conn, r) for r in item_rows]
        case["lost_asset_ids"] = [r["asset_id"] for r in item_rows]
        case["open_item_count"] = sum(1 for r in item_rows if r["status"] == "open")
        case["recovered_item_count"] = sum(
            1 for r in item_rows if r["status"] == "recovered"
        )
        case["closed"] = row["status"] == "closed"
        return case

    def get_loss_case(self, case_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM loss_cases WHERE id=?",
                               (str(case_id),)).fetchone()
            if row is None:
                raise NotFoundError("遗失登记单", case_id)
            return self._serialize_loss_case(conn, row)

    def list_loss_cases(
        self,
        *,
        status: str | None = None,
        reservation_id: str | None = None,
        campus_id: str | None = None,
        class_id: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM loss_cases"
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            if status not in ("open", "closed"):
                raise ServiceError("未知遗失单状态", status=400, code="bad_request")
            clauses.append("status=?")
            params.append(status)
        if reservation_id:
            clauses.append("reservation_id=?")
            params.append(str(reservation_id))
        if campus_id:
            clauses.append("campus_id=?")
            params.append(str(campus_id))
        if class_id:
            clauses.append("class_id=?")
            params.append(str(class_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY registered_at_minute ASC, id ASC"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._serialize_loss_case(conn, row) for row in rows]

    def list_loss_items(
        self,
        *,
        status: str | None = None,
        reservation_id: str | None = None,
        asset_id: str | None = None,
        open_only: bool = False,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM loss_items"
        clauses: list[str] = []
        params: list[Any] = []
        if open_only:
            clauses.append("status='open'")
        elif status is not None:
            if status not in ("open", "recovered"):
                raise ServiceError("未知遗失项状态", status=400, code="bad_request")
            clauses.append("status=?")
            params.append(status)
        if reservation_id:
            clauses.append("reservation_id=?")
            params.append(str(reservation_id))
        if asset_id:
            clauses.append("asset_id=?")
            params.append(str(asset_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._serialize_loss_item(conn, row) for row in rows]

    # ------------------------------------------------------- found reports

    def _parse_candidate(self, raw: Any, index: int) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ServiceError(f"第 {index + 1} 个候选必须是对象",
                               status=400, code="bad_request")
        loss_item_id = raw.get("loss_item_id")
        reservation_id = raw.get("reservation_id") or raw.get("reservation")
        asset_id = raw.get("asset_id") or raw.get("asset")
        parsed_id: int | None = None
        if loss_item_id is not None:
            if isinstance(loss_item_id, bool):
                raise ServiceError("loss_item_id 必须是整数", status=400, code="bad_request")
            if isinstance(loss_item_id, int):
                parsed_id = loss_item_id
            elif isinstance(loss_item_id, str) and loss_item_id.strip().isdigit():
                parsed_id = int(loss_item_id.strip())
            else:
                raise ServiceError("loss_item_id 必须是整数", status=400, code="bad_request")
        if parsed_id is None and (not reservation_id or not asset_id):
            raise ServiceError(
                "每个候选必须给出 loss_item_id，或同时给出 reservation_id 与 asset_id",
                status=400, code="bad_request",
            )
        return {
            "loss_item_id": parsed_id,
            "reservation_id": str(reservation_id).strip() if reservation_id else None,
            "asset_id": str(asset_id).strip() if asset_id else None,
            "position": index,
        }

    def register_found_report(self, data: dict[str, Any]) -> dict[str, Any]:
        data = data or {}
        campus_id = data.get("campus_id") or data.get("found_campus_id")
        if not campus_id:
            raise ServiceError("campus_id（拾获校区）不能为空",
                               status=400, code="bad_request")
        campus_id = str(campus_id).strip()
        self.get_campus(campus_id)

        raw_candidates = data.get("candidates")
        if raw_candidates is None and (data.get("reservation_id") and data.get("asset_id")):
            raw_candidates = [{
                "loss_item_id": data.get("loss_item_id"),
                "reservation_id": data.get("reservation_id"),
                "asset_id": data.get("asset_id"),
            }]
        if not isinstance(raw_candidates, list) or not raw_candidates:
            raise ServiceError(
                "candidates 必须是非空数组：每份拾获报告至少给出一个候选遗失",
                status=400, code="found-report-needs-candidates",
            )
        parsed_candidates = [
            self._parse_candidate(raw, index) for index, raw in enumerate(raw_candidates)
        ]
        report_id = str(
            data.get("report_id") or data.get("id") or _new_id("RPT")
        ).strip()
        note = data.get("note")

        with self.db.transaction() as conn:
            now_minute = self._clock_minute(conn)
            now_ts = utc_now()
            if conn.execute("SELECT 1 FROM found_reports WHERE report_id=?",
                            (report_id,)).fetchone():
                raise ConflictError(f"拾获报告编号已存在: {report_id}",
                                    code="found-report-exists")

            resolved: list[tuple[Any, dict[str, Any]]] = []
            seen_item_ids: set[int] = set()
            seen_keys: set[tuple[str, str]] = set()
            for candidate in parsed_candidates:
                loss_item = None
                if candidate["loss_item_id"] is not None:
                    loss_item = conn.execute(
                        "SELECT * FROM loss_items WHERE id=?",
                        (candidate["loss_item_id"],),
                    ).fetchone()
                if loss_item is None and candidate["reservation_id"] and candidate["asset_id"]:
                    loss_item = conn.execute(
                        "SELECT * FROM loss_items WHERE reservation_id=? AND asset_id=?",
                        (candidate["reservation_id"], candidate["asset_id"]),
                    ).fetchone()
                if loss_item is None:
                    raise NotFoundError(
                        "候选遗失项",
                        candidate["loss_item_id"]
                        or f"{candidate['reservation_id']}/{candidate['asset_id']}",
                    )
                if loss_item["status"] != "open":
                    raise ConflictError(
                        "候选指向的遗失项已经结清（已被认领找回），不能再作为待辨认候选",
                        code="candidate-loss-not-open",
                        details={"loss_item_id": loss_item["id"],
                                 "reservation_id": loss_item["reservation_id"],
                                 "asset_id": loss_item["asset_id"],
                                 "status": loss_item["status"]},
                    )
                key = (loss_item["reservation_id"], loss_item["asset_id"])
                if loss_item["id"] in seen_item_ids or key in seen_keys:
                    raise ServiceError("同一份报告的候选不能重复指向同一笔遗失",
                                       status=400, code="duplicate-candidate")
                seen_item_ids.add(loss_item["id"])
                seen_keys.add(key)
                resolved.append((loss_item, candidate))

            conn.execute(
                """
                INSERT INTO found_reports
                    (report_id, campus_id, status, registered_at_minute, registered_at, note)
                VALUES (?, ?, 'active', ?, ?, ?)
                """,
                (report_id, campus_id, now_minute, now_ts, note),
            )
            for loss_item, candidate in resolved:
                conn.execute(
                    """
                    INSERT INTO found_report_candidates
                        (report_id, loss_item_id, reservation_id, asset_id, position)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (report_id, loss_item["id"], loss_item["reservation_id"],
                     loss_item["asset_id"], candidate["position"]),
                )
            self._audit(conn, "found-report-registered", "found-report", report_id, {
                "campus_id": campus_id,
                "clock_minute": now_minute,
                "candidates": [
                    {"loss_item_id": li["id"], "reservation_id": li["reservation_id"],
                     "asset_id": li["asset_id"]}
                    for li, _ in resolved
                ],
            })
        return self.get_found_report(report_id)

    def _candidate_views(self, conn: Any, report_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT fc.id AS candidate_id, fc.report_id, fc.loss_item_id, fc.position,
                   fc.reservation_id AS listed_reservation_id,
                   fc.asset_id AS listed_asset_id,
                   li.status AS loss_status, li.reservation_id AS loss_reservation_id,
                   li.asset_id AS loss_asset_id, li.loss_case_id,
                   a.label AS asset_label
              FROM found_report_candidates fc
              JOIN loss_items li ON li.id = fc.loss_item_id
              LEFT JOIN assets a ON a.asset_id = li.asset_id
             WHERE fc.report_id=?
             ORDER BY fc.position, fc.id
            """,
            (report_id,),
        ).fetchall()
        views = []
        for row in rows:
            valid = row["loss_status"] == "open"
            views.append({
                "candidate_id": row["candidate_id"],
                "loss_item_id": row["loss_item_id"],
                "loss_case_id": row["loss_case_id"],
                "reservation_id": row["loss_reservation_id"],
                "asset_id": row["loss_asset_id"],
                "asset_label": row["asset_label"],
                "listed_reservation_id": row["listed_reservation_id"],
                "listed_asset_id": row["listed_asset_id"],
                "loss_status": row["loss_status"],
                "valid": valid,
                "invalid_reason": None if valid else f"loss-{row['loss_status']}",
                "position": row["position"],
            })
        return views

    def _serialize_found_report(
        self, conn: Any, row: Any, matching: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        report = dict(row)
        report["campus_name"] = self._campus_name(conn, row["campus_id"])
        candidates = self._candidate_views(conn, row["report_id"])
        forced_id = None
        if matching is not None:
            forced_id = matching["forced_by_report"].get(row["report_id"])
        for candidate in candidates:
            candidate["forced"] = (
                forced_id is not None and candidate["loss_item_id"] == forced_id
            )
        report["candidates"] = candidates
        report["forced_loss_item_id"] = forced_id
        report["confirmable"] = forced_id is not None and row["status"] == "active"
        if row["status"] == "claimed" and row["claimed_loss_item_id"] is not None:
            loss_row = conn.execute(
                "SELECT * FROM loss_items WHERE id=?",
                (row["claimed_loss_item_id"],),
            ).fetchone()
            report["claim"] = (
                self._serialize_loss_item(conn, loss_row) if loss_row else None
            )
        else:
            report["claim"] = None
        return report

    def get_found_report(self, report_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM found_reports WHERE report_id=?",
                               (str(report_id),)).fetchone()
            if row is None:
                raise NotFoundError("拾获报告", report_id)
            matching = self._matching_view(conn)
            return self._serialize_found_report(conn, row, matching)

    def list_found_reports(
        self,
        *,
        status: str | None = None,
        campus_id: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM found_reports"
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            if status not in ("active", "withdrawn", "claimed"):
                raise ServiceError("未知拾获报告状态", status=400, code="bad_request")
            clauses.append("status=?")
            params.append(status)
        if campus_id:
            clauses.append("campus_id=?")
            params.append(str(campus_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY registered_at_minute ASC, report_id ASC"
        with self.db.connect() as conn:
            matching = self._matching_view(conn)
            rows = conn.execute(sql, params).fetchall()
            return [self._serialize_found_report(conn, row, matching) for row in rows]

    def withdraw_found_report(
        self, report_id: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = data or {}
        reason = data.get("reason") or data.get("withdraw_reason")
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM found_reports WHERE report_id=?",
                               (str(report_id),)).fetchone()
            if row is None:
                raise NotFoundError("拾获报告", report_id)
            rid = row["report_id"]
            if row["status"] == "withdrawn":
                raise ConflictError("该拾获报告已经撤回，不能重复撤回",
                                    code="report-already-withdrawn")
            if row["status"] == "claimed":
                raise ConflictError(
                    "该报告的认领已经确认结清，不能撤回；报告仍可查询",
                    code="report-already-claimed",
                    details={"claimed_loss_item_id": row["claimed_loss_item_id"]},
                )
            now_minute = self._clock_minute(conn)
            now_ts = utc_now()
            conn.execute(
                """
                UPDATE found_reports
                   SET status='withdrawn', withdrawn_at_minute=?, withdrawn_at=?,
                       withdraw_reason=?
                 WHERE report_id=?
                """,
                (now_minute, now_ts, reason, rid),
            )
            self._audit(conn, "found-report-withdrawn", "found-report", rid, {
                "clock_minute": now_minute, "reason": reason,
            })
        return self.get_found_report(rid)

    # ------------------------------------------------------- matching view

    def _claim_brief(
        self, conn: Any, report_row: Any, loss_row: Any
    ) -> dict[str, Any]:
        asset = conn.execute(
            "SELECT label, nominal_mass_g FROM assets WHERE asset_id=?",
            (loss_row["asset_id"],),
        ).fetchone()
        report_campus = conn.execute(
            "SELECT name FROM campuses WHERE id=?", (report_row["campus_id"],)
        ).fetchone()
        loss_campus = conn.execute(
            "SELECT name FROM campuses WHERE id=?", (loss_row["campus_id"],)
        ).fetchone()
        class_row = conn.execute(
            "SELECT name FROM classes WHERE id=?", (loss_row["class_id"],)
        ).fetchone()
        return {
            "report_id": report_row["report_id"],
            "report_campus_id": report_row["campus_id"],
            "report_campus_name": report_campus["name"] if report_campus else None,
            "loss_item_id": loss_row["id"],
            "loss_case_id": loss_row["loss_case_id"],
            "reservation_id": loss_row["reservation_id"],
            "class_id": loss_row["class_id"],
            "class_name": class_row["name"] if class_row else None,
            "asset_id": loss_row["asset_id"],
            "asset_label": asset["label"] if asset else None,
            "last_known_campus_id": loss_row["campus_id"],
            "last_known_campus_name": loss_campus["name"] if loss_campus else None,
        }

    def _matching_view(self, conn: Any) -> dict[str, Any]:
        now_minute = self._clock_minute(conn)
        report_rows = conn.execute(
            "SELECT * FROM found_reports WHERE status='active' "
            "ORDER BY registered_at_minute ASC, report_id ASC"
        ).fetchall()
        open_rows = conn.execute(
            "SELECT * FROM loss_items WHERE status='open' ORDER BY id"
        ).fetchall()
        open_items = {row["id"]: row for row in open_rows}

        report_infos: list[dict[str, Any]] = []
        edges: list[tuple[str, list[int]]] = []
        for report in report_rows:
            candidates = self._candidate_views(conn, report["report_id"])
            valid_ids = [c["loss_item_id"] for c in candidates if c["valid"]]
            report_infos.append({
                "report_id": report["report_id"],
                "campus_id": report["campus_id"],
                "campus_name": self._campus_name(conn, report["campus_id"]),
                "registered_at_minute": report["registered_at_minute"],
                "candidates": candidates,
                "valid_candidate_loss_item_ids": valid_ids,
            })
            edges.append((report["report_id"], valid_ids))

        analysis = analyze_report_matching(edges)
        forced_by_report: dict[str, int] = analysis["forced_by_report"]

        for info in report_infos:
            forced_id = forced_by_report.get(info["report_id"])
            info["forced_loss_item_id"] = forced_id
            info["confirmable"] = forced_id is not None
            for candidate in info["candidates"]:
                candidate["forced"] = (
                    forced_id is not None
                    and candidate["loss_item_id"] == forced_id
                )

        forced_claims: list[dict[str, Any]] = []
        for report_id, loss_item_id in sorted(forced_by_report.items()):
            report_row = next(r for r in report_rows if r["report_id"] == report_id)
            loss_row = open_items[loss_item_id]
            forced_claims.append(self._claim_brief(conn, report_row, loss_row))

        return {
            "clock_minute": now_minute,
            "max_matching_size": analysis["max_matching_size"],
            "active_report_count": len(report_rows),
            "open_loss_count": len(open_rows),
            "forced_by_report": forced_by_report,
            "forced_claims": forced_claims,
            "reports": report_infos,
        }

    def loss_matching(self) -> dict[str, Any]:
        """Global ambiguity analysis: currently confirmable forced claims."""
        with self.db.connect() as conn:
            return self._matching_view(conn)

    def loss_overview(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            clock_minute = self._clock_minute(conn)

            def count(sql: str, params: tuple[Any, ...] = ()) -> int:
                return int(conn.execute(sql, params).fetchone()[0])

            counts = {
                "loss_cases_total": count("SELECT COUNT(*) FROM loss_cases"),
                "loss_cases_open": count(
                    "SELECT COUNT(*) FROM loss_cases WHERE status='open'"),
                "loss_cases_closed": count(
                    "SELECT COUNT(*) FROM loss_cases WHERE status='closed'"),
                "loss_items_open": count(
                    "SELECT COUNT(*) FROM loss_items WHERE status='open'"),
                "loss_items_recovered": count(
                    "SELECT COUNT(*) FROM loss_items WHERE status='recovered'"),
                "found_reports_active": count(
                    "SELECT COUNT(*) FROM found_reports WHERE status='active'"),
                "found_reports_withdrawn": count(
                    "SELECT COUNT(*) FROM found_reports WHERE status='withdrawn'"),
                "found_reports_claimed": count(
                    "SELECT COUNT(*) FROM found_reports WHERE status='claimed'"),
            }
        return {"clock_minute": clock_minute, "counts": counts,
                "matching": self.loss_matching()}

    # ------------------------------------------------------- confirm claim

    def _resolve_expected_loss(
        self, conn: Any, data: dict[str, Any]
    ) -> Any:
        loss_item_id = data.get("loss_item_id")
        if loss_item_id is not None:
            if isinstance(loss_item_id, bool):
                raise ServiceError("loss_item_id 必须是整数",
                                   status=400, code="bad_request")
            if isinstance(loss_item_id, int):
                item_id = loss_item_id
            elif isinstance(loss_item_id, str) and loss_item_id.strip().isdigit():
                item_id = int(loss_item_id.strip())
            else:
                raise ServiceError("loss_item_id 必须是整数",
                                   status=400, code="bad_request")
            return conn.execute("SELECT * FROM loss_items WHERE id=?",
                                 (item_id,)).fetchone()
        reservation_id = data.get("reservation_id") or data.get("reservation")
        asset_id = data.get("asset_id") or data.get("asset")
        if reservation_id and asset_id:
            return conn.execute(
                "SELECT * FROM loss_items WHERE reservation_id=? AND asset_id=?",
                (str(reservation_id), str(asset_id)),
            ).fetchone()
        raise ServiceError(
            "确认认领需要提交预期遗失项：loss_item_id，或 reservation_id + asset_id",
            status=400, code="bad_request",
        )

    def confirm_found_claim(
        self, report_id: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = data or {}
        rid = str(report_id).strip()
        with self.db.transaction() as conn:
            report = conn.execute(
                "SELECT * FROM found_reports WHERE report_id=?", (rid,)
            ).fetchone()
            if report is None:
                raise NotFoundError("拾获报告", rid)
            if report["status"] == "withdrawn":
                raise ConflictError(
                    "该拾获报告已撤回，不能确认认领",
                    code="report-withdrawn",
                    details={"report_id": rid},
                )
            if report["status"] == "claimed":
                raise ConflictError(
                    "该报告已经确认认领，重复请求不会再次结清或入库",
                    code="report-already-claimed",
                    details={"report_id": rid,
                             "claimed_loss_item_id": report["claimed_loss_item_id"]},
                )

            # Re-judge against the clues that are valid RIGHT NOW, inside the
            # same write transaction so concurrent registrations/withdrawals
            # and claims linearize with this decision.
            matching = self._matching_view(conn)
            forced_loss_item_id = matching["forced_by_report"].get(rid)

            expected = self._resolve_expected_loss(conn, data)
            if expected is None:
                raise NotFoundError("预期认领的遗失项",
                                    data.get("loss_item_id")
                                    or f"{data.get('reservation_id')}/{data.get('asset_id')}")
            if expected["status"] != "open":
                raise ConflictError(
                    "预期认领的遗失项已经结清，不能再次认领",
                    code="claim-loss-already-recovered",
                    details={"loss_item_id": expected["id"],
                             "status": expected["status"]},
                )
            listed = conn.execute(
                "SELECT 1 FROM found_report_candidates "
                "WHERE report_id=? AND loss_item_id=?",
                (rid, expected["id"]),
            ).fetchone()
            if listed is None:
                raise ServiceError(
                    f"遗失项 {expected['reservation_id']}/{expected['asset_id']} "
                    "不在该报告的候选清单中",
                    status=400, code="claim-candidate-not-listed",
                    details={"report_id": rid, "loss_item_id": expected["id"]},
                )

            report_analysis = next(
                (r for r in matching["reports"] if r["report_id"] == rid), None
            )
            if forced_loss_item_id != expected["id"]:
                raise ConflictError(
                    "按当前所有待辨认报告的最大匹配分配，该报告不能唯一确定到"
                    "所提交的遗失项；候选不唯一或线索已变化，不改变归属和位置",
                    code="claim-not-determinable",
                    details={
                        "report_id": rid,
                        "expected_loss_item_id": expected["id"],
                        "expected": {
                            "reservation_id": expected["reservation_id"],
                            "asset_id": expected["asset_id"],
                        },
                        "forced_loss_item_id": forced_loss_item_id,
                        "max_matching_size": matching["max_matching_size"],
                        "report_analysis": report_analysis,
                        "forced_claims": matching["forced_claims"],
                    },
                )

            now_minute = self._clock_minute(conn)
            now_ts = utc_now()
            recovered_campus_id = report["campus_id"]

            settled = conn.execute(
                """
                UPDATE loss_items
                   SET status='recovered', recovered_report_id=?,
                       recovered_campus_id=?, recovered_at_minute=?, recovered_at=?
                 WHERE id=? AND status='open'
                """,
                (rid, recovered_campus_id, now_minute, now_ts, expected["id"]),
            )
            if settled.rowcount != 1:  # pragma: no cover - guarded by txn lock
                raise ConflictError(
                    "遗失项状态已变化，认领未生效", code="claim-state-changed"
                )
            claimed = conn.execute(
                """
                UPDATE found_reports
                   SET status='claimed', claimed_loss_item_id=?,
                       claimed_at_minute=?, claimed_at=?
                 WHERE report_id=? AND status='active'
                """,
                (expected["id"], now_minute, now_ts, rid),
            )
            if claimed.rowcount != 1:  # pragma: no cover - guarded by txn lock
                raise ConflictError(
                    "报告状态已变化，认领未生效", code="claim-state-changed"
                )

            # The identified entity is placed into the finding campus's
            # turnover stock at the current minute.
            conn.execute(
                """
                INSERT INTO asset_location_events
                    (asset_id, minute, kind, campus_id, shuttle_id, reservation_id,
                     detail_json, created_at)
                VALUES (?, ?, 'recovered', ?, NULL, ?, ?, ?)
                """,
                (expected["asset_id"], now_minute, recovered_campus_id,
                 expected["reservation_id"],
                 _json_dumps({"report_id": rid,
                              "loss_item_id": expected["id"],
                              "loss_case_id": expected["loss_case_id"],
                              "recovered_at_minute": now_minute}),
                 now_ts),
            )

            open_remaining = conn.execute(
                "SELECT COUNT(*) AS c FROM loss_items "
                "WHERE loss_case_id=? AND status='open'",
                (expected["loss_case_id"],),
            ).fetchone()["c"]
            case_closed = False
            if int(open_remaining) == 0:
                conn.execute(
                    "UPDATE loss_cases SET status='closed', "
                    "closed_at_minute=?, closed_at=? WHERE id=?",
                    (now_minute, now_ts, expected["loss_case_id"]),
                )
                case_closed = True

            # Confirmed recovery is the only event that releases a lost item's
            # locked guarantee: the shares keep their original account_id, so
            # the quota returns to the exact account that funded this item at
            # pickup.  A mere found report / clue never reaches this point.
            guarantee_release = self.release_guarantee_for_assets(
                conn, expected["reservation_id"], [expected["asset_id"]],
                minute=now_minute, reason="loss-recovered",
                ref=f"{rid}:loss-item-{expected['id']}",
            )

            self._audit(conn, "found-claim-confirmed", "found-report", rid, {
                "clock_minute": now_minute,
                "loss_item_id": expected["id"],
                "loss_case_id": expected["loss_case_id"],
                "reservation_id": expected["reservation_id"],
                "asset_id": expected["asset_id"],
                "recovered_campus_id": recovered_campus_id,
                "loss_case_closed": case_closed,
                "guarantee_release": guarantee_release,
            })
            summary = self._replan(
                conn, reason=f"found-claim-confirmed:{rid}:loss-item-{expected['id']}"
            )
            case_id = expected["loss_case_id"]

        return {
            "report": self.get_found_report(rid),
            "claim": {
                "report_id": rid,
                "loss_item_id": expected["id"],
                "loss_case_id": case_id,
                "reservation_id": expected["reservation_id"],
                "class_id": expected["class_id"],
                "asset_id": expected["asset_id"],
                "recovered_campus_id": recovered_campus_id,
                "recovered_at_minute": now_minute,
                "loss_case_closed": case_closed,
            },
            "guarantee_release": guarantee_release,
            "loss_case": self.get_loss_case(case_id),
            "matching": self.loss_matching(),
            "replan": summary,
        }
