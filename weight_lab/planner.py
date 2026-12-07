"""Deterministic cross-campus routing and capacity planning.

The planner is intentionally dependency-free and exact for the small teaching
scale:

* A reservation contributes one fixed, non-substitutable asset set and one
  usage window ``[start, end)`` at a campus.
* Each asset's timeline is a chain of usage tasks; two tasks of the same asset
  must not overlap (same entity can never serve two orders at once).
* Movement happens on integer-minute shuttles.  Consecutive legs allow
  same-minute handoff (``next.depart >= prev.arrive``).
* Every leg consumes one shared seat on its shuttle; all assets and all
  reservations share the same capacity.
* Already confirmed loadings / receipts / pickups / returns are frozen facts
  represented by the service as initial asset states or locked tasks.

Search is exhaustive backtracking over enumerated route options with a fixed
deterministic order, so the persisted "current loading arrangement" is stable
for a given world state and replayable after restart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ShuttleInfo:
    id: str
    origin: str
    destination: str
    depart: int
    arrive: int
    capacity: int


@dataclass(frozen=True)
class PathLeg:
    shuttle_id: str
    origin: str
    destination: str
    depart: int
    arrive: int


@dataclass(frozen=True)
class RoutePath:
    legs: tuple[PathLeg, ...] = ()

    @property
    def final_arrive(self) -> int:
        return self.legs[-1].arrive if self.legs else -1

    def shuttle_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for leg in self.legs:
            counts[leg.shuttle_id] = counts.get(leg.shuttle_id, 0) + 1
        return counts

    def as_dicts(self) -> list[dict[str, Any]]:
        return [
            {
                "shuttle_id": leg.shuttle_id,
                "from_campus_id": leg.origin,
                "to_campus_id": leg.destination,
                "depart_minute": leg.depart,
                "arrive_minute": leg.arrive,
            }
            for leg in self.legs
        ]


@dataclass
class UsageTask:
    reservation_id: str
    asset_id: str
    campus_id: str
    start_minute: int
    end_minute: int
    seq: int
    locked: bool = False  # already physically picked up


@dataclass(frozen=True)
class InitialState:
    """Projected location of one asset at the current clock minute."""

    kind: str  # 'campus' | 'blocked'
    campus_id: str | None = None
    ready_minute: int | None = None
    reason: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Gap:
    gap_id: str
    reservation_id: str
    asset_id: str
    target_campus_id: str
    deadline_minute: int
    options: list[RoutePath] = field(default_factory=list)


@dataclass
class PlannedLeg:
    reservation_id: str
    asset_id: str
    shuttle_id: str
    leg_position: int
    depart_minute: int
    arrive_minute: int


@dataclass
class PlanOutcome:
    feasible: bool
    failure: str | None = None
    blocked_assets: list[str] = field(default_factory=list)
    overlap_assets: list[str] = field(default_factory=list)
    no_route_gaps: list[dict[str, str]] = field(default_factory=list)
    legs: list[PlannedLeg] = field(default_factory=list)
    routes: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    assigned_paths: dict[str, RoutePath] = field(default_factory=dict)
    search_nodes: int = 0


# ---------------------------------------------------------------------------
# Route enumeration
# ---------------------------------------------------------------------------

MAX_DEPTH = 8
MAX_PATHS_PER_GAP = 120
MAX_SEARCH_NODES = 200_000


def enumerate_paths(
    shuttles: dict[str, ShuttleInfo],
    *,
    origin_campus: str,
    target_campus: str,
    earliest_minute: int,
    deadline_minute: int,
    now_minute: int,
) -> list[RoutePath]:
    """Enumerate deterministic feasible paths from origin to target by deadline.

    The first leg cannot depart before ``max(earliest, now)``: an unconfirmed
    shuttle whose departure minute has already passed is no longer bookable.
    Empty path is returned when the asset is already at the target campus.
    """
    first_earliest = max(int(earliest_minute), int(now_minute))
    results: list[RoutePath] = []
    nodes = 0

    def dfs(campus: str, current_time: int, used: tuple[str, ...], legs: list[PathLeg]) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > MAX_SEARCH_NODES or len(results) >= MAX_PATHS_PER_GAP:
            return
        if campus == target_campus:
            results.append(RoutePath(tuple(legs)))
            return
        if len(legs) >= MAX_DEPTH:
            return
        candidates = [
            shuttle
            for shuttle in shuttles.values()
            if shuttle.origin == campus
            and shuttle.id not in used
            and shuttle.depart >= current_time
            and shuttle.arrive <= deadline_minute
        ]
        # Prefer earlier arrival, then earlier departure, then stable id.
        candidates.sort(key=lambda s: (s.arrive, s.depart, s.id))
        for shuttle in candidates:
            leg = PathLeg(
                shuttle_id=shuttle.id,
                origin=shuttle.origin,
                destination=shuttle.destination,
                depart=shuttle.depart,
                arrive=shuttle.arrive,
            )
            dfs(
                shuttle.destination,
                shuttle.arrive,
                used + (shuttle.id,),
                [*legs, leg],
            )
            if len(results) >= MAX_PATHS_PER_GAP or nodes > MAX_SEARCH_NODES:
                return

    dfs(origin_campus, first_earliest, (), [])
    # Stable, preference-ordered option list: fewer legs, earlier arrival, ids.
    results.sort(key=lambda path: (len(path.legs), path.final_arrive,
                                   [leg.shuttle_id for leg in path.legs]))
    return results


# ---------------------------------------------------------------------------
# Gap construction + capacity CSP
# ---------------------------------------------------------------------------


def _build_gaps(
    tasks_by_asset: dict[str, list[UsageTask]],
    initial_by_asset: dict[str, InitialState],
    shuttles: dict[str, ShuttleInfo],
    now_minute: int,
) -> tuple[list[Gap], PlanOutcome | None]:
    gaps: list[Gap] = []
    blocked: list[str] = []
    overlaps: list[str] = []
    no_route: list[dict[str, str]] = []

    for asset_id, tasks in tasks_by_asset.items():
        ordered = sorted(tasks, key=lambda t: (t.start_minute, t.end_minute, t.seq,
                                               t.reservation_id))
        for prev, nxt in zip(ordered, ordered[1:]):
            if prev.end_minute > nxt.start_minute:
                overlaps.append(asset_id)

        initial = initial_by_asset.get(asset_id)
        cur_campus: str | None = None
        cur_ready = now_minute
        have_state = False
        release_blocked = False

        for task in ordered:
            if task.locked:
                # Actual pickup already happened: the whole group is physically
                # at the reservation campus; no inbound leg is planned.
                cur_campus = task.campus_id
                have_state = True
                if now_minute >= task.end_minute:
                    # Planned end reached without an actual return: the asset
                    # cannot be released for any later task.
                    release_blocked = True
                else:
                    cur_ready = task.end_minute
                continue

            if release_blocked:
                blocked.append(asset_id)
                continue

            if not have_state:
                if initial is None or initial.kind == "blocked":
                    blocked.append(asset_id)
                    continue
                cur_campus = initial.campus_id or ""
                cur_ready = int(initial.ready_minute or now_minute)
                have_state = True

            gap_id = f"{task.reservation_id}::{asset_id}"
            options = enumerate_paths(
                shuttles,
                origin_campus=cur_campus or "",
                target_campus=task.campus_id,
                earliest_minute=cur_ready,
                deadline_minute=task.start_minute,
                now_minute=now_minute,
            )
            gap = Gap(
                gap_id=gap_id,
                reservation_id=task.reservation_id,
                asset_id=asset_id,
                target_campus_id=task.campus_id,
                deadline_minute=task.start_minute,
                options=options,
            )
            gaps.append(gap)
            if not options:
                no_route.append({
                    "reservation_id": task.reservation_id,
                    "asset_id": asset_id,
                    "from_campus_id": cur_campus or "",
                    "to_campus_id": task.campus_id,
                    "deadline_minute": str(task.start_minute),
                    "earliest_minute": str(max(cur_ready, now_minute)),
                })
            # After the usage window the asset is released at the same campus
            # at the planned end minute (same-minute handoff allowed).
            cur_campus = task.campus_id
            cur_ready = task.end_minute

    if blocked:
        return gaps, PlanOutcome(False, failure="asset-blocked", blocked_assets=sorted(set(blocked)))
    if overlaps:
        return gaps, PlanOutcome(False, failure="usage-overlap", overlap_assets=sorted(set(overlaps)))
    if no_route:
        return gaps, PlanOutcome(False, failure="no-route", no_route_gaps=no_route)
    return gaps, None


def _assign_capacity(
    gaps: list[Gap],
    shuttles: dict[str, ShuttleInfo],
) -> tuple[bool, dict[str, RoutePath], int]:
    capacities = {sid: s.capacity for sid, s in shuttles.items()}
    usage = {sid: 0 for sid in capacities}
    assignment: dict[str, RoutePath] = {}
    nodes = 0

    # Most constrained gap first (fewest route options), stable tie break.
    order = sorted(range(len(gaps)), key=lambda i: (len(gaps[i].options), gaps[i].gap_id))

    def backtrack(k: int) -> bool:
        nonlocal nodes
        if k == len(order):
            return True
        nodes += 1
        if nodes > MAX_SEARCH_NODES:
            return False
        gap = gaps[order[k]]
        for path in gap.options:
            counts = path.shuttle_counts()
            if any(usage[sid] + count > capacities[sid] for sid, count in counts.items()):
                continue
            for sid, count in counts.items():
                usage[sid] += count
            assignment[gap.gap_id] = path
            if backtrack(k + 1):
                return True
            del assignment[gap.gap_id]
            for sid, count in counts.items():
                usage[sid] -= count
        return False

    ok = backtrack(0)
    return ok, assignment, nodes


def solve_plan(
    *,
    tasks_by_asset: dict[str, list[UsageTask]],
    initial_by_asset: dict[str, InitialState],
    shuttles: dict[str, ShuttleInfo],
    now_minute: int,
) -> PlanOutcome:
    """Find one deterministic feasible plan for the given task set."""
    gaps, early_failure = _build_gaps(
        tasks_by_asset, initial_by_asset, shuttles, now_minute
    )
    if early_failure is not None:
        early_failure.search_nodes = 0
        return early_failure

    if not gaps:
        return PlanOutcome(True)

    ok, assignment, nodes = _assign_capacity(gaps, shuttles)
    if not ok:
        return PlanOutcome(
            False,
            failure="capacity-conflict",
            search_nodes=nodes,
            no_route_gaps=[
                {"gap_id": g.gap_id, "asset_id": g.asset_id,
                 "reservation_id": g.reservation_id}
                for g in gaps
            ],
        )

    legs: list[PlannedLeg] = []
    routes: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for gap in gaps:
        path = assignment[gap.gap_id]
        route_dicts: list[dict[str, Any]] = []
        for position, leg in enumerate(path.legs, start=1):
            legs.append(PlannedLeg(
                reservation_id=gap.reservation_id,
                asset_id=gap.asset_id,
                shuttle_id=leg.shuttle_id,
                leg_position=position,
                depart_minute=leg.depart,
                arrive_minute=leg.arrive,
            ))
            route_dicts.append({
                "position": position,
                "shuttle_id": leg.shuttle_id,
                "from_campus_id": leg.origin,
                "to_campus_id": leg.destination,
                "depart_minute": leg.depart,
                "arrive_minute": leg.arrive,
            })
        routes[(gap.reservation_id, gap.asset_id)] = route_dicts

    return PlanOutcome(
        True,
        legs=legs,
        routes=routes,
        assigned_paths=assignment,
        search_nodes=nodes,
    )
