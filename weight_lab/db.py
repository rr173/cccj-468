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
