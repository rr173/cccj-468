"""SQLite schema and connection helpers for the shared weight laboratory."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


SCHEMA = r"""
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS classes (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id            TEXT PRIMARY KEY,
    class_id      TEXT NOT NULL REFERENCES classes(id) ON DELETE RESTRICT,
    code          TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    min_mass_g    TEXT NOT NULL,
    max_mass_g    TEXT NOT NULL,
    description   TEXT,
    created_at    TEXT NOT NULL,
    CHECK (CAST(min_mass_g AS REAL) <= CAST(max_mass_g AS REAL))
);

CREATE TABLE IF NOT EXISTS assets (
    asset_id               TEXT PRIMARY KEY,
    label                  TEXT NOT NULL,
    nominal_mass_g         TEXT,
    calibration_state      TEXT NOT NULL DEFAULT 'valid'
                           CHECK (calibration_state IN ('valid', 'expired', 'corrected', 'recalled')),
    calibration_due_date   TEXT,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS measurements (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    measurement_no  TEXT NOT NULL,
    version         INTEGER NOT NULL,
    kind            TEXT NOT NULL
                    CHECK (kind IN ('individual', 'difference', 'sum')),
    asset_id        TEXT REFERENCES assets(asset_id) ON DELETE RESTRICT,
    asset_a_id      TEXT REFERENCES assets(asset_id) ON DELETE RESTRICT,
    asset_b_id      TEXT REFERENCES assets(asset_id) ON DELETE RESTRICT,
    lower_g         TEXT NOT NULL,
    upper_g         TEXT NOT NULL,
    unit            TEXT NOT NULL DEFAULT 'g',
    observed_at     TEXT,
    registered_at   TEXT NOT NULL,
    note            TEXT,
    is_current      INTEGER NOT NULL DEFAULT 1,
    is_effective    INTEGER NOT NULL DEFAULT 1,
    superseded_by_id INTEGER REFERENCES measurements(id) ON DELETE SET NULL,
    replacement_note TEXT,
    UNIQUE (measurement_no, version),
    CHECK (CAST(lower_g AS REAL) <= CAST(upper_g AS REAL)),
    CHECK (
        (kind = 'individual' AND asset_id IS NOT NULL AND asset_a_id IS NULL AND asset_b_id IS NULL)
        OR
        (kind IN ('difference', 'sum') AND asset_a_id IS NOT NULL AND asset_b_id IS NOT NULL
         AND asset_id IS NULL AND asset_a_id <> asset_b_id)
    )
);

CREATE INDEX IF NOT EXISTS idx_measurements_no_current
    ON measurements(measurement_no, is_current);
CREATE INDEX IF NOT EXISTS idx_measurements_assets
    ON measurements(asset_id, asset_a_id, asset_b_id);

CREATE TABLE IF NOT EXISTS combinations (
    id                  TEXT PRIMARY KEY,
    code                TEXT NOT NULL UNIQUE,
    class_id            TEXT NOT NULL REFERENCES classes(id) ON DELETE RESTRICT,
    project_id          TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
    status              TEXT NOT NULL DEFAULT 'issued'
                        CHECK (status IN ('issued', 'suspended', 'revoked')),
    created_at          TEXT NOT NULL,
    issued_at           TEXT NOT NULL,
    basis_snapshot      TEXT NOT NULL,
    last_evaluated_at   TEXT,
    last_result_json    TEXT,
    suspension_reason   TEXT
);

CREATE INDEX IF NOT EXISTS idx_combinations_class_status
    ON combinations(class_id, status);
CREATE INDEX IF NOT EXISTS idx_combinations_project
    ON combinations(project_id);

CREATE TABLE IF NOT EXISTS combination_items (
    combination_id  TEXT NOT NULL REFERENCES combinations(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE RESTRICT,
    PRIMARY KEY (combination_id, asset_id),
    UNIQUE (combination_id, position)
);

CREATE INDEX IF NOT EXISTS idx_combination_items_asset
    ON combination_items(asset_id);

CREATE TABLE IF NOT EXISTS state_evaluations (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    combination_id      TEXT NOT NULL REFERENCES combinations(id) ON DELETE CASCADE,
    evaluated_at        TEXT NOT NULL,
    trigger             TEXT NOT NULL,
    ok                  INTEGER NOT NULL,
    measurement_feasible INTEGER NOT NULL,
    min_total_g         TEXT,
    max_total_g         TEXT,
    project_min_g       TEXT NOT NULL,
    project_max_g       TEXT NOT NULL,
    calibration_ok      INTEGER NOT NULL,
    reason              TEXT,
    details_json        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_state_evaluations_combo
    ON state_evaluations(combination_id, id);

CREATE TABLE IF NOT EXISTS issue_batches (
    id              TEXT PRIMARY KEY,
    class_id        TEXT NOT NULL REFERENCES classes(id) ON DELETE RESTRICT,
    combination_id  TEXT REFERENCES combinations(id) ON DELETE SET NULL,
    occurred_at     TEXT NOT NULL,
    registered_at   TEXT NOT NULL,
    note            TEXT
);

CREATE TABLE IF NOT EXISTS issue_lines (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id        TEXT NOT NULL REFERENCES issue_batches(id) ON DELETE CASCADE,
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE RESTRICT,
    class_id        TEXT NOT NULL REFERENCES classes(id) ON DELETE RESTRICT,
    issued_at       TEXT NOT NULL,
    returned_at     TEXT,
    return_item_id  INTEGER,
    note            TEXT
);

-- A physical entity can have at most one open issue line at any time.
CREATE UNIQUE INDEX IF NOT EXISTS ux_issue_lines_open_asset
    ON issue_lines(asset_id) WHERE returned_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_issue_lines_class_open
    ON issue_lines(class_id, returned_at);

CREATE TABLE IF NOT EXISTS return_batches (
    id              TEXT PRIMARY KEY,
    class_id        TEXT NOT NULL REFERENCES classes(id) ON DELETE RESTRICT,
    occurred_at     TEXT NOT NULL,
    registered_at   TEXT NOT NULL,
    note            TEXT
);

CREATE TABLE IF NOT EXISTS return_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    return_batch_id TEXT NOT NULL REFERENCES return_batches(id) ON DELETE CASCADE,
    issue_line_id   INTEGER NOT NULL REFERENCES issue_lines(id) ON DELETE RESTRICT,
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE RESTRICT,
    class_id        TEXT NOT NULL REFERENCES classes(id) ON DELETE RESTRICT,
    returned_at     TEXT NOT NULL,
    UNIQUE (issue_line_id)
);

CREATE TABLE IF NOT EXISTS calibration_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE RESTRICT,
    event_type      TEXT NOT NULL
                    CHECK (event_type IN ('expired', 'recalibrated', 'corrected', 'recalled')),
    occurred_at     TEXT NOT NULL,
    registered_at   TEXT NOT NULL,
    due_date        TEXT,
    measurement_id  INTEGER REFERENCES measurements(id) ON DELETE SET NULL,
    note            TEXT
);

CREATE INDEX IF NOT EXISTS idx_calibration_events_asset
    ON calibration_events(asset_id, id);

CREATE TABLE IF NOT EXISTS audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    actor       TEXT NOT NULL DEFAULT 'local-teacher',
    action      TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id   TEXT,
    details_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_events_entity
    ON audit_events(entity_type, entity_id, id);

-- ======================================================================
-- Cross-campus shuttle circulation (integer-minute clock, reservations)
-- ======================================================================

CREATE TABLE IF NOT EXISTS campuses (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- The keeper-advanced integer-minute clock.  Exactly one row (id=1).
CREATE TABLE IF NOT EXISTS clock_state (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    current_minute  INTEGER NOT NULL DEFAULT 0 CHECK (current_minute >= 0),
    updated_at      TEXT NOT NULL
);

-- One-time registration of an entity that has no open issue line, joining
-- the cross-campus circulation network with a recorded starting campus.
CREATE TABLE IF NOT EXISTS circulation_assets (
    asset_id               TEXT PRIMARY KEY REFERENCES assets(asset_id) ON DELETE RESTRICT,
    start_campus_id        TEXT NOT NULL REFERENCES campuses(id) ON DELETE RESTRICT,
    registered_at_minute   INTEGER NOT NULL CHECK (registered_at_minute >= 0),
    registered_at          TEXT NOT NULL,
    note                   TEXT
);

CREATE TABLE IF NOT EXISTS shuttles (
    id                     TEXT PRIMARY KEY,
    code                   TEXT UNIQUE,
    origin_campus_id       TEXT NOT NULL REFERENCES campuses(id) ON DELETE RESTRICT,
    destination_campus_id  TEXT NOT NULL REFERENCES campuses(id) ON DELETE RESTRICT,
    depart_minute          INTEGER NOT NULL,
    arrive_minute          INTEGER NOT NULL,
    capacity               INTEGER NOT NULL CHECK (capacity >= 1),
    registered_at_minute   INTEGER NOT NULL CHECK (registered_at_minute >= 0),
    registered_at          TEXT NOT NULL,
    note                   TEXT,
    CHECK (origin_campus_id <> destination_campus_id),
    CHECK (depart_minute < arrive_minute),
    CHECK (depart_minute >= registered_at_minute)
);

CREATE INDEX IF NOT EXISTS idx_shuttles_route
    ON shuttles(origin_campus_id, destination_campus_id, depart_minute);

-- Exactly one loading confirmation per shuttle trip.
CREATE TABLE IF NOT EXISTS shuttle_load_confirms (
    shuttle_id           TEXT PRIMARY KEY REFERENCES shuttles(id) ON DELETE RESTRICT,
    confirmed_at_minute  INTEGER NOT NULL,
    confirmed_at         TEXT NOT NULL,
    note                 TEXT
);

-- The frozen actual manifest of a confirmed trip (one row per loaded entity).
CREATE TABLE IF NOT EXISTS shuttle_loads (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    shuttle_id          TEXT NOT NULL REFERENCES shuttles(id) ON DELETE CASCADE,
    asset_id            TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE RESTRICT,
    confirmed_at_minute INTEGER NOT NULL,
    UNIQUE (shuttle_id, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_shuttle_loads_asset ON shuttle_loads(asset_id);

-- Whole-vehicle destination receipt, at most one per shuttle.
CREATE TABLE IF NOT EXISTS shuttle_receipts (
    shuttle_id        TEXT PRIMARY KEY REFERENCES shuttles(id) ON DELETE RESTRICT,
    signed_at_minute  INTEGER NOT NULL,
    signed_at         TEXT NOT NULL,
    note              TEXT
);

-- Cross-campus experiment reservations bound to an already issued combination.
CREATE TABLE IF NOT EXISTS reservations (
    id                  TEXT PRIMARY KEY,
    combination_id      TEXT NOT NULL REFERENCES combinations(id) ON DELETE RESTRICT,
    class_id            TEXT NOT NULL REFERENCES classes(id) ON DELETE RESTRICT,
    campus_id           TEXT NOT NULL REFERENCES campuses(id) ON DELETE RESTRICT,
    start_minute        INTEGER NOT NULL CHECK (start_minute >= 0),
    end_minute          INTEGER NOT NULL,
    seq                 INTEGER NOT NULL UNIQUE,
    status              TEXT NOT NULL
                        CHECK (status IN ('waiting', 'confirmed', 'picked_up',
                                          'completed', 'cancelled', 'expired')),
    wait_reason         TEXT,
    decision_json       TEXT,
    created_at          TEXT NOT NULL,
    created_minute      INTEGER NOT NULL CHECK (created_minute >= 0),
    cancelled_at_minute INTEGER,
    cancelled_at        TEXT,
    cancel_reason       TEXT,
    note                TEXT,
    CHECK (end_minute > start_minute),
    CHECK (start_minute >= created_minute)
);

CREATE INDEX IF NOT EXISTS idx_reservations_status_seq
    ON reservations(status, seq);
CREATE INDEX IF NOT EXISTS idx_reservations_combo
    ON reservations(combination_id);
CREATE INDEX IF NOT EXISTS idx_reservations_campus_window
    ON reservations(campus_id, start_minute, end_minute);

-- Actual whole-set pickup at the reservation start minute.
CREATE TABLE IF NOT EXISTS reservation_pickups (
    reservation_id      TEXT PRIMARY KEY REFERENCES reservations(id) ON DELETE CASCADE,
    picked_at_minute    INTEGER NOT NULL,
    picked_at           TEXT NOT NULL,
    note                TEXT
);

CREATE TABLE IF NOT EXISTS reservation_pickup_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id  TEXT NOT NULL REFERENCES reservations(id) ON DELETE CASCADE,
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE RESTRICT,
    UNIQUE (reservation_id, asset_id)
);

-- Actual whole-set return at/after the planned end minute; assets stay at campus.
CREATE TABLE IF NOT EXISTS reservation_returns (
    reservation_id     TEXT PRIMARY KEY REFERENCES reservations(id) ON DELETE CASCADE,
    returned_at_minute INTEGER NOT NULL,
    returned_at        TEXT NOT NULL,
    note               TEXT
);

CREATE TABLE IF NOT EXISTS reservation_return_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id  TEXT NOT NULL REFERENCES reservations(id) ON DELETE CASCADE,
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE RESTRICT,
    UNIQUE (reservation_id, asset_id)
);

-- Append-only physical location ledger. The latest row per asset is its
-- current location: campus event kinds leave it on a campus, 'loaded' leaves
-- it aboard the referenced shuttle until the matching 'signed' event.
CREATE TABLE IF NOT EXISTS asset_location_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE RESTRICT,
    minute          INTEGER NOT NULL,
    kind            TEXT NOT NULL
                    CHECK (kind IN ('registered', 'loaded', 'signed',
                                    'picked_up', 'returned')),
    campus_id       TEXT REFERENCES campuses(id) ON DELETE RESTRICT,
    shuttle_id      TEXT REFERENCES shuttles(id) ON DELETE RESTRICT,
    reservation_id  TEXT REFERENCES reservations(id) ON DELETE RESTRICT,
    detail_json     TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ale_asset_id ON asset_location_events(asset_id, id);
CREATE INDEX IF NOT EXISTS idx_ale_shuttle ON asset_location_events(shuttle_id, id);

-- Current planner loading arrangement (rebuilt on every replan). One row per
-- asset leg assigned to an as-yet-unconfirmed shuttle for a selected order.
CREATE TABLE IF NOT EXISTS plan_legs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id   TEXT NOT NULL REFERENCES reservations(id) ON DELETE CASCADE,
    asset_id         TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
    shuttle_id       TEXT NOT NULL REFERENCES shuttles(id) ON DELETE CASCADE,
    leg_position     INTEGER NOT NULL,
    depart_minute    INTEGER NOT NULL,
    arrive_minute    INTEGER NOT NULL,
    UNIQUE (reservation_id, asset_id, shuttle_id)
);

CREATE INDEX IF NOT EXISTS idx_plan_legs_shuttle ON plan_legs(shuttle_id);
CREATE INDEX IF NOT EXISTS idx_plan_legs_reservation ON plan_legs(reservation_id);
"""


class Database:
    def __init__(self, path: str | Path = "weight_lab.db") -> None:
        self.path = str(path)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        parent = Path(self.path).parent
        if str(parent) not in ("", "."):
            parent.mkdir(parents=True, exist_ok=True)
        connection = self.connect()
        try:
            connection.executescript(SCHEMA)
            connection.commit()
        finally:
            connection.close()
