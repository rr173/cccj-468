"""Guarantee accounts and per-item guarantee commitments.

This mixin extends :class:`LabService` with the school credit-line subsystem
required by the cross-campus guarantee workflow:

* keepers open ``guarantee_accounts`` with a non-negative integer quota and
  adjust it; lowering below the still-unreleased *locked* (actually picked-up)
  guarantee is rejected; every adjustment triggers a full replan in the same
  write transaction;
* a guaranteed reservation submits, for every combination item, a positive
  integer required amount and the set of accounts allowed to fund it; one item
  may be split across several accounts;
* during the order-preserving replan, guarantee feasibility is solved as a
  deterministic integer bipartite flow (source -> item demand -> allowed
  account -> account residual quota).  The check is global over all selected
  not-yet-picked commitments, so unreceived funding sources may be
  reconfigured and an earlier flexible order can be moved off an account that a
  later single-account order uniquely needs;
* at whole-set pickup the current planned shares become ``locked`` and are
  frozen (no account switch); whole-group return releases them all; a loss
  registration releases only the physically returned subset; a confirmed
  recovery releases the lost item's shares back to the *original* accounts;
* reaching the planned end minute, calibration suspension or a found-item
  clue never releases a locked occupancy.

Every ledger number is derived from persisted allocation rows, so restart,
concurrency and duplicate requests can neither double-occupy nor
double-release: all mutations run inside ``BEGIN IMMEDIATE`` transactions and
share transitions use conditional ``UPDATE ... WHERE phase=...``.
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
# Integer parsing
# ---------------------------------------------------------------------------


def parse_nonneg_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ServiceError(f"{field} 必须是非负整数", status=400,
                           code="guarantee-amount-invalid")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.strip().isdigit():
        result = int(value.strip())
    else:
        raise ServiceError(f"{field} 必须是非负整数", status=400,
                           code="guarantee-amount-invalid")
    if result < 0:
        raise ServiceError(f"{field} 不能为负数", status=400,
                           code="guarantee-amount-invalid")
    return result


def parse_positive_int(value: Any, field: str) -> int:
    result = parse_nonneg_int(value, field)
    if result <= 0:
        raise ServiceError(f"{field} 必须是正整数（至少为 1）", status=400,
                           code="guarantee-amount-invalid")
    return result


# ---------------------------------------------------------------------------
# Deterministic integer allocation via Dinic max flow
# ---------------------------------------------------------------------------


class _FlowEdge:
    __slots__ = ("to", "rev", "cap", "orig_cap", "key")

    def __init__(self, to: int, rev: int, cap: int, key: Any = None) -> None:
        self.to = to
        self.rev = rev
        self.cap = cap
        self.orig_cap = cap
        self.key = key  # (reservation_id, asset_id, account_id) for item edges


class _Dinic:
    def __init__(self, n: int) -> None:
        self.graph: list[list[_FlowEdge]] = [[] for _ in range(n)]

    def add_edge(self, fr: int, to: int, cap: int, key: Any = None) -> _FlowEdge:
        forward = _FlowEdge(to, len(self.graph[to]), cap, key)
        backward = _FlowEdge(fr, len(self.graph[fr]), 0)
        self.graph[fr].append(forward)
        self.graph[to].append(backward)
        return forward

    def max_flow(self, source: int, sink: int) -> int:
        total = 0
        n = len(self.graph)
        while True:
            level = [-1] * n
            level[source] = 0
            queue: list[int] = [source]
            head = 0
            while head < len(queue):
                node = queue[head]
                head += 1
                for edge in self.graph[node]:
                    if edge.cap > 0 and level[edge.to] < 0:
                        level[edge.to] = level[node] + 1
                        queue.append(edge.to)
            if level[sink] < 0:
                return total
            ptr = [0] * n

            def dfs(node: int, pushed: int) -> int:
                if node == sink:
                    return pushed
                while ptr[node] < len(self.graph[node]):
                    edge = self.graph[node][ptr[node]]
                    if edge.cap > 0 and level[edge.to] == level[node] + 1:
                        sent = dfs(edge.to, min(pushed, edge.cap))
                        if sent:
                            edge.cap -= sent
                            self.graph[edge.to][edge.rev].cap += sent
                            return sent
                    ptr[node] += 1
                return 0

            while True:
                sent = dfs(source, 10**18)
                if not sent:
                    break
                total += sent


def solve_guarantee_allocation(
    *,
    quotas: dict[str, int],
    locked_usage: dict[str, int],
    requests: Sequence[tuple[str, Sequence[dict[str, Any]]]],
) -> tuple[dict[tuple[str, str, str], int] | None, dict[str, Any]]:
    """Find a deterministic integer funding split for all requested items.

    Network: source -> item demand node (cap = required amount) -> allowed
    account node (cap = required) -> sink (cap = quota minus locked usage).
    A maximum flow equal to total demand is exactly the simultaneous
    guarantee feasibility condition.  The net flow on each item/account edge
    becomes one positive allocation share (zero flows are omitted).

    Returns ``(assignment, diagnostics)``; ``assignment`` is ``None`` when no
    feasible split exists.
    """
    items: list[tuple[str, dict[str, Any]]] = []
    account_ids: set[str] = set()
    total_demand = 0
    for reservation_id, req_items in requests:
        for item in req_items:
            amount = int(item["amount"])
            items.append((reservation_id, item))
            total_demand += amount
            account_ids.update(str(a) for a in item["account_ids"])

    residual: dict[str, int] = {}
    for account_id in sorted(account_ids):
        residual[account_id] = int(quotas.get(account_id, 0)) - int(
            locked_usage.get(account_id, 0)
        )
    if any(value < 0 for value in residual.values()):
        return None, {
            "reason": "locked-usage-exceeds-quota",
            "required_total": total_demand,
            "account_residual": residual,
        }

    # Node layout: 0=source, 1=sink, then item nodes, then account nodes.
    source = 0
    sink = 1
    item_node: dict[tuple[str, str], int] = {}
    next_node = 2
    for reservation_id, item in items:
        item_node[(reservation_id, str(item["asset_id"]))] = next_node
        next_node += 1
    account_node = {account_id: next_node + i for i, account_id in enumerate(sorted(account_ids))}
    dinic = _Dinic(next_node + len(account_node))

    item_edges: list[tuple[tuple[str, str, str], _FlowEdge, int]] = []
    for reservation_id, item in items:
        aid = str(item["asset_id"])
        amount = int(item["amount"])
        node = item_node[(reservation_id, aid)]
        dinic.add_edge(source, node, amount)
        for account_id in sorted(str(a) for a in item["account_ids"]):
            edge = dinic.add_edge(
                node, account_node[account_id], amount,
                key=(reservation_id, aid, account_id),
            )
            item_edges.append(((reservation_id, aid, account_id), edge, amount))
    for account_id, node in account_node.items():
        dinic.add_edge(node, sink, residual[account_id])

    flowed = dinic.max_flow(source, sink)
    diagnostics = {
        "required_total": total_demand,
        "max_allocatable": flowed,
        "shortfall": max(0, total_demand - flowed),
        "account_residual": residual,
    }
    if flowed < total_demand:
        return None, diagnostics

    assignment: dict[tuple[str, str, str], int] = {}
    for key, edge, original_cap in item_edges:
        net = original_cap - edge.cap
        if net > 0:
            assignment[key] = int(net)
    return assignment, diagnostics


# ---------------------------------------------------------------------------
# Service mixin
# ---------------------------------------------------------------------------


class GuaranteeMixin:
    # ------------------------------------------------- request normalization

    def parse_guarantee_spec(
        self, data: dict[str, Any], combo_asset_ids: Sequence[str]
    ) -> list[dict[str, Any]] | None:
        """Validate the ``guarantees`` payload and return combo-ordered specs.

        Returns ``None`` for an ordinary reservation (no guarantee field).
        """
        if "guarantees" not in data and "guarantee" not in data \
                and "guarantee_items" not in data:
            return None
        raw = data.get("guarantees", data.get("guarantee", data.get("guarantee_items")))
        if raw is None:
            return None
        if not isinstance(raw, list) or not raw:
            raise ServiceError(
                "guarantees 必须是非空数组：对配组内每件砝码提交一条担保请求",
                status=400, code="guarantee-request-invalid",
            )
        combo_ids = [str(a) for a in combo_asset_ids]
        combo_set = set(combo_ids)
        by_asset: dict[str, dict[str, Any]] = {}
        for index, entry in enumerate(raw):
            if not isinstance(entry, dict):
                raise ServiceError(f"第 {index + 1} 条担保请求必须是对象",
                                   status=400, code="guarantee-request-invalid")
            aid_raw = entry.get("asset_id") or entry.get("asset")
            if aid_raw is None or str(aid_raw).strip() == "":
                raise ServiceError(f"第 {index + 1} 条担保请求缺少 asset_id",
                                   status=400, code="guarantee-request-invalid")
            aid = str(aid_raw).strip()
            if aid not in combo_set:
                raise ServiceError(
                    f"担保请求中的砝码 {aid} 不在配组内（担保只能针对配组实件）",
                    status=400, code="guarantee-asset-not-in-combination",
                    details={"asset_id": aid, "combination_asset_ids": combo_ids},
                )
            if aid in by_asset:
                raise ServiceError(f"砝码 {aid} 的担保请求重复提交",
                                   status=400, code="guarantee-duplicate-item")
            amount = parse_positive_int(
                entry.get("amount", entry.get("required_amount",
                        entry.get("required", entry.get("required_quota",
                                entry.get("quota"))))),
                f"guarantees[{index}].amount",
            )
            accounts_raw = entry.get("account_ids", entry.get("accounts",
                                     entry.get("account_id", entry.get("account"))))
            if accounts_raw is None:
                accounts_raw = []
            if isinstance(accounts_raw, (str, int)) and not isinstance(accounts_raw, bool):
                accounts_raw = [accounts_raw]
            if not isinstance(accounts_raw, (list, tuple)) or not accounts_raw:
                raise ServiceError(
                    f"砝码 {aid} 的担保请求必须给出至少一个允许出资的账户 account_ids",
                    status=400, code="guarantee-accounts-required",
                )
            account_ids: list[str] = []
            for raw_account in accounts_raw:
                if isinstance(raw_account, bool) or raw_account is None:
                    raise ServiceError("担保账户编号必须是字符串",
                                       status=400, code="guarantee-account-invalid")
                account_id = str(raw_account).strip()
                if account_id and account_id not in account_ids:
                    account_ids.append(account_id)
            if not account_ids:
                raise ServiceError(f"砝码 {aid} 的允许出资账户不能为空",
                                   status=400, code="guarantee-accounts-required")
            by_asset[aid] = {
                "asset_id": aid,
                "amount": amount,
                "account_ids": sorted(account_ids),
            }
        missing = [aid for aid in combo_ids if aid not in by_asset]
        extra = [aid for aid in by_asset if aid not in combo_set]
        if missing or extra or len(by_asset) != len(combo_ids):
            raise ServiceError(
                "担保请求必须对配组内每件砝码各提交一条（正整数额度与允许账户），"
                "不能多也不能少",
                status=400, code="guarantee-coverage-mismatch",
                details={"combination_asset_ids": combo_ids,
                         "missing_asset_ids": missing,
                         "extra_asset_ids": extra,
                         "submitted_asset_ids": sorted(by_asset)},
            )
        return [by_asset[aid] for aid in combo_ids]

    def insert_guarantee_spec(self, conn: Any, reservation_id: str,
                              spec: Sequence[dict[str, Any]]) -> None:
        """Persist parsed guarantee requests inside the reservation txn."""
        for position, item in enumerate(spec):
            for account_id in item["account_ids"]:
                if not conn.execute(
                    "SELECT 1 FROM guarantee_accounts WHERE account_id=?",
                    (account_id,),
                ).fetchone():
                    raise NotFoundError("担保账户", account_id)
            cursor = conn.execute(
                """
                INSERT INTO reservation_guarantee_items
                    (reservation_id, asset_id, required_amount, position)
                VALUES (?, ?, ?, ?)
                """,
                (reservation_id, item["asset_id"], item["amount"], position),
            )
            item_id = int(cursor.lastrowid)
            for account_position, account_id in enumerate(item["account_ids"]):
                conn.execute(
                    """
                    INSERT INTO reservation_guarantee_accounts
                        (request_item_id, account_id, position)
                    VALUES (?, ?, ?)
                    """,
                    (item_id, account_id, account_position),
                )

    # ------------------------------------------------------------- accounts

    def create_guarantee_account(self, data: dict[str, Any]) -> dict[str, Any]:
        data = data or {}
        account_id = str(
            data.get("account_id") or data.get("id") or _new_id("GA")
        ).strip()
        name_raw = data.get("name")
        name = str(name_raw).strip() if name_raw is not None and str(name_raw).strip() else account_id
        quota = parse_nonneg_int(
            data.get("quota", data.get("initial_quota", 0)), "quota"
        )
        note = data.get("note")
        with self.db.transaction() as conn:
            now_minute = self._clock_minute(conn)
            now_ts = utc_now()
            if conn.execute(
                "SELECT 1 FROM guarantee_accounts WHERE account_id=?", (account_id,)
            ).fetchone():
                raise ConflictError(f"担保账户编号已存在: {account_id}",
                                    code="guarantee-account-exists")
            conn.execute(
                """
                INSERT INTO guarantee_accounts
                    (account_id, name, quota, created_at_minute, created_at,
                     updated_at_minute, updated_at, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (account_id, name, quota, now_minute, now_ts,
                 now_minute, now_ts, note),
            )
            self._audit(conn, "guarantee-account-created", "guarantee-account",
                        account_id, {"name": name, "quota": quota,
                                     "clock_minute": now_minute})
        return self.get_guarantee_account(account_id)

    def adjust_guarantee_quota(self, account_id: str,
                               data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        aid = str(account_id).strip()
        new_quota = parse_nonneg_int(
            data.get("quota", data.get("new_quota", data.get("amount"))), "quota"
        )
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM guarantee_accounts WHERE account_id=?", (aid,)
            ).fetchone()
            if row is None:
                raise NotFoundError("担保账户", aid)
            locked_used = self._account_locked_usage(conn, aid)
            if new_quota < locked_used:
                raise ConflictError(
                    f"账户 {aid} 的新额度 {new_quota} 低于未释放的实领担保 "
                    f"{locked_used}；实领锁定来源在整组/逐件释放前不能被额度下调突破",
                    code="guarantee-quota-below-locked",
                    details={"account_id": aid, "requested_quota": new_quota,
                             "locked_used": locked_used,
                             "minimum_quota": locked_used},
                )
            old_quota = int(row["quota"])
            now_minute = self._clock_minute(conn)
            now_ts = utc_now()
            conn.execute(
                """
                UPDATE guarantee_accounts
                   SET quota=?, updated_at_minute=?, updated_at=?
                 WHERE account_id=?
                """,
                (new_quota, now_minute, now_ts, aid),
            )
            self._audit(conn, "guarantee-quota-adjusted", "guarantee-account", aid, {
                "old_quota": old_quota, "new_quota": new_quota,
                "locked_used_at_adjust": locked_used,
                "clock_minute": now_minute,
                "reason": data.get("reason") or data.get("note"),
            })
            # Every quota change immediately rebuilds commitments in the same
            # write transaction; planned (un-picked) sources are re-solved.
            summary = self._replan(
                conn, reason=f"guarantee-quota-adjust:{aid}:{old_quota}->{new_quota}"
            )
        result = self.get_guarantee_account(aid)
        result["previous_quota"] = old_quota
        result["replan"] = summary
        return result

    # ------------------------------------------------------------- ledger

    @staticmethod
    def _account_locked_usage(conn: Any, account_id: str) -> int:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(amount), 0) AS total
              FROM guarantee_allocations
             WHERE account_id=? AND phase='locked'
            """,
            (account_id,),
        ).fetchone()
        return int(row["total"])

    def _account_usage(self, conn: Any, account_id: str) -> dict[str, int]:
        rows = conn.execute(
            """
            SELECT phase, COALESCE(SUM(amount), 0) AS total
              FROM guarantee_allocations
             WHERE account_id=? AND phase IN ('planned', 'locked')
             GROUP BY phase
            """,
            (account_id,),
        ).fetchall()
        totals = {r["phase"]: int(r["total"]) for r in rows}
        locked = totals.get("locked", 0)
        committed = totals.get("planned", 0)
        return {"locked_used": locked, "committed_used": committed,
                "used_total": locked + committed}

    def _serialize_allocation(self, row: Any, *, account_name: str | None = None,
                              asset_label: str | None = None) -> dict[str, Any]:
        item = dict(row)
        item["amount"] = int(item["amount"])
        item["account_name"] = account_name
        item["asset_label"] = asset_label
        return item

    def _locked_detail_rows(self, conn: Any, account_id: str, phase: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            f"""
            SELECT ga.id AS allocation_id, ga.reservation_id, ga.asset_id,
                   ga.account_id, ga.amount, ga.phase,
                   ga.created_at_minute, ga.locked_at_minute,
                   ga.released_at_minute, ga.release_reason, ga.release_ref,
                   r.status AS reservation_status, r.seq AS reservation_seq,
                   r.start_minute AS reservation_start_minute,
                   r.end_minute AS reservation_end_minute,
                   a.label AS asset_label, gc.name AS account_name
              FROM guarantee_allocations ga
              JOIN reservations r ON r.id = ga.reservation_id
              JOIN assets a ON a.asset_id = ga.asset_id
              JOIN guarantee_accounts gc ON gc.account_id = ga.account_id
             WHERE ga.account_id=? AND ga.phase=?
             ORDER BY ga.locked_at_minute IS NULL, ga.locked_at_minute,
                      ga.created_at_minute, ga.id
            """,
            (account_id, phase),
        ).fetchall()
        return [dict(r) for r in rows]

    def _released_detail_rows(self, conn: Any, account_id: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT ga.id AS allocation_id, ga.reservation_id, ga.asset_id,
                   ga.account_id, ga.amount, ga.phase,
                   ga.locked_at_minute, ga.released_at_minute,
                   ga.release_reason, ga.release_ref,
                   r.status AS reservation_status,
                   a.label AS asset_label, gc.name AS account_name
              FROM guarantee_allocations ga
              JOIN reservations r ON r.id = ga.reservation_id
              JOIN assets a ON a.asset_id = ga.asset_id
              JOIN guarantee_accounts gc ON gc.account_id = ga.account_id
             WHERE ga.account_id=? AND ga.phase='released'
             ORDER BY ga.released_at_minute DESC, ga.id DESC
             LIMIT ?
            """,
            (account_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def _serialize_account(self, conn: Any, row: Any, *, include_history: bool = False) -> dict[str, Any]:
        account = dict(row)
        account["quota"] = int(account["quota"])
        usage = self._account_usage(conn, account["account_id"])
        quota = account["quota"]
        account.update(usage)
        account["available_quota"] = quota - usage["used_total"]
        account["locked_details"] = self._locked_detail_rows(
            conn, account["account_id"], "locked"
        )
        account["committed_details"] = self._locked_detail_rows(
            conn, account["account_id"], "planned"
        )
        account["locked_detail_count"] = len(account["locked_details"])
        account["committed_detail_count"] = len(account["committed_details"])
        if include_history:
            account["released_details"] = self._released_detail_rows(
                conn, account["account_id"]
            )
            allowed_rows = conn.execute(
                """
                SELECT rgi.reservation_id, rgi.asset_id, rgi.required_amount,
                       rgi.position, r.status AS reservation_status,
                       r.start_minute, r.end_minute
                  FROM reservation_guarantee_accounts rga
                  JOIN reservation_guarantee_items rgi ON rgi.id = rga.request_item_id
                  JOIN reservations r ON r.id = rgi.reservation_id
                 WHERE rga.account_id=?
                 ORDER BY r.seq, rgi.position, rgi.asset_id
                """,
                (account["account_id"],),
            ).fetchall()
            account["allowed_requests"] = [dict(r) for r in allowed_rows]
        return account

    def list_guarantee_accounts(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM guarantee_accounts ORDER BY created_at_minute, account_id"
            ).fetchall()
            return [self._serialize_account(conn, row) for row in rows]

    def get_guarantee_account(self, account_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM guarantee_accounts WHERE account_id=?", (str(account_id),)
            ).fetchone()
            if row is None:
                raise NotFoundError("担保账户", account_id)
            return self._serialize_account(conn, row, include_history=True)

    def list_guarantee_allocations(
        self,
        *,
        account_id: str | None = None,
        reservation_id: str | None = None,
        asset_id: str | None = None,
        phase: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT ga.*, gc.name AS account_name, a.label AS asset_label
              FROM guarantee_allocations ga
              JOIN guarantee_accounts gc ON gc.account_id=ga.account_id
              JOIN assets a ON a.asset_id=ga.asset_id
        """
        clauses: list[str] = []
        params: list[Any] = []
        if account_id:
            clauses.append("ga.account_id=?")
            params.append(str(account_id))
        if reservation_id:
            clauses.append("ga.reservation_id=?")
            params.append(str(reservation_id))
        if asset_id:
            clauses.append("ga.asset_id=?")
            params.append(str(asset_id))
        if phase is not None:
            if phase not in ("planned", "locked", "released"):
                raise ServiceError("未知担保占用阶段", status=400, code="bad_request")
            clauses.append("ga.phase=?")
            params.append(phase)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY ga.reservation_id, ga.asset_id, ga.account_id, ga.id"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._serialize_allocation(
                row, account_name=row["account_name"], asset_label=row["asset_label"]
            ) for row in rows]

    def guarantee_overview(self) -> dict[str, Any]:
        accounts = self.list_guarantee_accounts()
        with self.db.connect() as conn:
            phase_rows = conn.execute(
                "SELECT phase, COUNT(*) AS c, COALESCE(SUM(amount),0) AS total "
                "FROM guarantee_allocations GROUP BY phase"
            ).fetchall()
            phase_counts = {r["phase"]: {"rows": int(r["c"]), "amount": int(r["total"])}
                            for r in phase_rows}
            request_count = int(conn.execute(
                "SELECT COUNT(*) FROM reservation_guarantee_items"
            ).fetchone()[0])
            guaranteed_reservation_count = int(conn.execute(
                "SELECT COUNT(DISTINCT reservation_id) FROM reservation_guarantee_items"
            ).fetchone()[0])
        totals = {
            "account_count": len(accounts),
            "total_quota": sum(a["quota"] for a in accounts),
            "locked_amount": sum(a["locked_used"] for a in accounts),
            "committed_amount": sum(a["committed_used"] for a in accounts),
            "used_total": sum(a["used_total"] for a in accounts),
            "available_total": sum(a["available_quota"] for a in accounts),
            "guarantee_item_request_count": request_count,
            "guaranteed_reservation_count": guaranteed_reservation_count,
            "allocation_phases": phase_counts,
        }
        return {"clock_minute": self.get_clock()["minute"], "totals": totals,
                "accounts": accounts}

    # ------------------------------------------------- replan integration

    def guarantee_context(self, conn: Any) -> tuple[dict[str, int], dict[str, int],
                                                    dict[str, list[dict[str, Any]]]]:
        quotas = {
            r["account_id"]: int(r["quota"])
            for r in conn.execute("SELECT account_id, quota FROM guarantee_accounts")
        }
        locked_usage = {
            r["account_id"]: int(r["total"])
            for r in conn.execute(
                """
                SELECT account_id, SUM(amount) AS total
                  FROM guarantee_allocations WHERE phase='locked'
                 GROUP BY account_id
                """
            ).fetchall()
        }
        requests: dict[str, list[dict[str, Any]]] = {}
        item_rows = conn.execute(
            """
            SELECT id, reservation_id, asset_id, required_amount, position
              FROM reservation_guarantee_items
             ORDER BY reservation_id, position, id
            """
        ).fetchall()
        for item in item_rows:
            account_ids = [
                r["account_id"]
                for r in conn.execute(
                    """
                    SELECT account_id FROM reservation_guarantee_accounts
                     WHERE request_item_id=? ORDER BY position, id
                    """,
                    (item["id"],),
                ).fetchall()
            ]
            requests.setdefault(item["reservation_id"], []).append({
                "asset_id": item["asset_id"],
                "amount": int(item["required_amount"]),
                "account_ids": account_ids,
            })
        return quotas, locked_usage, requests

    def replace_planned_allocations(
        self, conn: Any, assignment: dict[tuple[str, str, str], int] | None,
        now_minute: int,
    ) -> int:
        """Rebuild all reconfigurable (not-yet-picked) funding shares."""
        conn.execute("DELETE FROM guarantee_allocations WHERE phase='planned'")
        if not assignment:
            return 0
        now_ts = utc_now()
        for (reservation_id, asset_id, account_id), amount in sorted(assignment.items()):
            conn.execute(
                """
                INSERT INTO guarantee_allocations
                    (reservation_id, asset_id, account_id, amount, phase,
                     created_at_minute, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'planned', ?, ?, ?)
                """,
                (reservation_id, asset_id, account_id, int(amount),
                 now_minute, now_ts, now_ts),
            )
        return len(assignment)

    # ------------------------------------------------- pickup / release

    def lock_reservation_guarantees(
        self, conn: Any, reservation_id: str, now_minute: int
    ) -> dict[str, Any] | None:
        """Freeze the current planned sources for a whole-set pickup.

        Called inside the pickup write transaction before the pickup facts are
        committed.  Validates coverage and the account cap invariant and
        transitions ``planned`` rows to ``locked`` in place (no account
        switch afterwards).
        """
        items = conn.execute(
            """
            SELECT id, asset_id, required_amount
              FROM reservation_guarantee_items
             WHERE reservation_id=? ORDER BY position, id
            """,
            (reservation_id,),
        ).fetchall()
        if not items:
            return None
        planned = conn.execute(
            """
            SELECT * FROM guarantee_allocations
             WHERE reservation_id=? AND phase='planned' ORDER BY id
            """,
            (reservation_id,),
        ).fetchall()
        shares_by_asset: dict[str, list[Any]] = {}
        for row in planned:
            shares_by_asset.setdefault(row["asset_id"], []).append(row)
        item_summaries: list[dict[str, Any]] = []
        account_add: dict[str, int] = {}
        for item in items:
            shares = shares_by_asset.get(item["asset_id"], [])
            share_sum = sum(int(r["amount"]) for r in shares)
            if share_sum != int(item["required_amount"]) or not shares:
                raise ConflictError(
                    "该担保预约的承诺来源与逐件请求额度不一致，不能在实领时锁定担保",
                    code="guarantee-commitment-mismatch",
                    details={"reservation_id": reservation_id,
                             "asset_id": item["asset_id"],
                             "required_amount": int(item["required_amount"]),
                             "planned_allocated": share_sum},
                )
            sources = []
            for row in shares:
                account_add[row["account_id"]] = (
                    account_add.get(row["account_id"], 0) + int(row["amount"])
                )
                sources.append({"account_id": row["account_id"],
                                "amount": int(row["amount"])})
            item_summaries.append({"asset_id": item["asset_id"],
                                   "required_amount": int(item["required_amount"]),
                                   "sources": sources})
        quotas = {
            r["account_id"]: int(r["quota"])
            for r in conn.execute("SELECT account_id, quota FROM guarantee_accounts")
        }
        for account_id, extra in account_add.items():
            locked_now = self._account_locked_usage(conn, account_id)
            if locked_now + extra > quotas.get(account_id, 0):
                raise ConflictError(
                    f"账户 {account_id} 额度不足以在实领时锁定担保",
                    code="guarantee-quota-exhausted",
                    details={"account_id": account_id, "quota": quotas.get(account_id, 0),
                             "locked_used": locked_now, "additional": extra},
                )
        now_ts = utc_now()
        cursor = conn.execute(
            """
            UPDATE guarantee_allocations
               SET phase='locked', locked_at_minute=?, updated_at=?
             WHERE reservation_id=? AND phase='planned'
            """,
            (now_minute, now_ts, reservation_id),
        )
        if cursor.rowcount != len(planned):  # pragma: no cover - txn lock guard
            raise ConflictError("担保锁定行数与承诺行数不一致，实领未生效",
                                code="guarantee-lock-state-changed")
        return {
            "locked_allocation_rows": len(planned),
            "account_amounts": account_add,
            "items": item_summaries,
            "locked_at_minute": now_minute,
        }

    def release_guarantee_for_assets(
        self,
        conn: Any,
        reservation_id: str,
        asset_ids: Sequence[str],
        *,
        minute: int,
        reason: str,
        ref: str | None,
    ) -> dict[str, Any]:
        """Release locked shares of the given items (whole return / partial)."""
        asset_ids = [str(a) for a in asset_ids]
        if not asset_ids:
            return {"released_rows": 0, "released_amount": 0, "items": []}
        placeholders = ",".join("?" for _ in asset_ids)
        rows = conn.execute(
            f"""
            SELECT id, asset_id, account_id, amount
              FROM guarantee_allocations
             WHERE reservation_id=? AND phase='locked'
               AND asset_id IN ({placeholders})
             ORDER BY asset_id, account_id, id
            """,
            [reservation_id, *asset_ids],
        ).fetchall()
        released_ids = [int(r["id"]) for r in rows]
        if released_ids:
            id_placeholders = ",".join("?" for _ in released_ids)
            conn.execute(
                f"""
                UPDATE guarantee_allocations
                   SET phase='released', released_at_minute=?,
                       release_reason=?, release_ref=?, updated_at=?
                 WHERE id IN ({id_placeholders}) AND phase='locked'
                """,
                [minute, reason, ref, utc_now(), *released_ids],
            )
        items: dict[str, dict[str, Any]] = {}
        total_amount = 0
        for row in rows:
            amount = int(row["amount"])
            total_amount += amount
            bucket = items.setdefault(row["asset_id"], {
                "asset_id": row["asset_id"], "released_amount": 0, "accounts": []
            })
            bucket["released_amount"] += amount
            bucket["accounts"].append({"account_id": row["account_id"], "amount": amount})
        return {
            "release_reason": reason,
            "release_ref": ref,
            "released_at_minute": minute,
            "released_rows": len(rows),
            "released_amount": total_amount,
            "items": [items[aid] for aid in asset_ids if aid in items],
        }

    def release_all_reservation_guarantees(
        self, conn: Any, reservation_id: str, *, minute: int,
        reason: str = "whole-return", ref: str | None = None,
    ) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT DISTINCT asset_id FROM guarantee_allocations "
            "WHERE reservation_id=? AND phase='locked'",
            (reservation_id,),
        ).fetchall()
        return self.release_guarantee_for_assets(
            conn, reservation_id, [r["asset_id"] for r in rows],
            minute=minute, reason=reason, ref=ref or reservation_id,
        )

    # ------------------------------------------------- reservation view

    def _guarantee_reservation_view(self, conn: Any, reservation_id: str) -> dict[str, Any] | None:
        items = conn.execute(
            """
            SELECT id, asset_id, required_amount, position
              FROM reservation_guarantee_items
             WHERE reservation_id=? ORDER BY position, id
            """,
            (reservation_id,),
        ).fetchall()
        if not items:
            return None
        alloc_rows = conn.execute(
            """
            SELECT ga.*, gc.name AS account_name
              FROM guarantee_allocations ga
              JOIN guarantee_accounts gc ON gc.account_id=ga.account_id
             WHERE ga.reservation_id=?
             ORDER BY ga.asset_id, ga.account_id, ga.id
            """,
            (reservation_id,),
        ).fetchall()
        alloc_by_asset: dict[str, list[dict[str, Any]]] = {}
        for row in alloc_rows:
            alloc_by_asset.setdefault(row["asset_id"], []).append(
                self._serialize_allocation(row, account_name=row["account_name"])
            )
        item_views: list[dict[str, Any]] = []
        total_required = 0
        active_amount = 0
        for item in items:
            required = int(item["required_amount"])
            total_required += required
            allowed = [
                r["account_id"]
                for r in conn.execute(
                    """
                    SELECT account_id FROM reservation_guarantee_accounts
                     WHERE request_item_id=? ORDER BY position, id
                    """,
                    (item["id"],),
                ).fetchall()
            ]
            allocs = alloc_by_asset.get(item["asset_id"], [])
            live = [a for a in allocs if a["phase"] in ("planned", "locked")]
            released = [a for a in allocs if a["phase"] == "released"]
            allocated = sum(int(a["amount"]) for a in live)
            released_amount = sum(int(a["amount"]) for a in released)
            active_amount += allocated
            if not live:
                state = "released" if released else "unallocated"
            elif any(a["phase"] == "locked" for a in live):
                state = "locked"
            else:
                state = "committed"
            item_views.append({
                "asset_id": item["asset_id"],
                "required_amount": required,
                "allowed_account_ids": allowed,
                "allocated_amount": allocated,
                "released_amount": released_amount,
                "state": state,
                "allocations": allocs,
            })
        reservation = conn.execute(
            "SELECT status FROM reservations WHERE id=?", (reservation_id,)
        ).fetchone()
        status = reservation["status"] if reservation else None
        item_states = [item["state"] for item in item_views]
        if item_states and all(state == "released" for state in item_states):
            # Whole-group return, or a loss case whose lost items were all
            # confirmed recovered: every guarantee share has been released.
            commitment_state = "released"
        elif any(state == "locked" for state in item_states):
            # Pickup froze sources; a subset may already have been released via
            # loss registration while the rest stays locked.
            commitment_state = "locked"
        elif any(state == "committed" for state in item_states):
            commitment_state = "committed"
        elif status == "confirmed":
            commitment_state = "uncommitted"
        elif status in ("cancelled", "expired"):
            commitment_state = "void"
        elif status == "completed":
            commitment_state = "released"
        else:
            commitment_state = "waiting"
        return {
            "enabled": True,
            "commitment_state": commitment_state,
            "reservation_status": status,
            "total_required_amount": total_required,
            "active_guarantee_amount": active_amount,
            "items": item_views,
        }
