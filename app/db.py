"""SQLite connection management and schema.

Storage model
-------------
* ``sheet_rows``  - one row per worksheet row. Rows are never physically
  removed; deletion sets a tombstone flag. The autoincrement ``id`` is the
  row's permanent identity and is what formula references point at.
  ``position`` is the 1-based index among the *alive* rows and is rebuilt
  after every layout edit inside the same transaction.
* ``cells``      - only non-empty cells are stored. A cell holds either a
  literal integer or a formula result (value / error). Formula structure
  lives in the ``formula*`` tables.
* ``formulas`` / ``formula_terms`` / ``formula_sum_ranges`` - parsed formula
  input. Cell references and sum-range members are stored as row identities,
  never as line numbers, so moves do not rewrite any formula.

WAL mode plus a single writer lock give readers a consistent snapshot that is
either the state before a whole batch or the state after it.
"""
from __future__ import annotations

import sqlite3
import threading

from .config import DB_PATH

_write_lock = threading.RLock()

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS sheets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    columns_json TEXT NOT NULL,
    revision    INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sheet_rows (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_id INTEGER NOT NULL REFERENCES sheets(id),
    position INTEGER NOT NULL,
    deleted  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_rows_sheet_pos
    ON sheet_rows(sheet_id, position);
CREATE INDEX IF NOT EXISTS idx_rows_sheet_alive
    ON sheet_rows(sheet_id, deleted, position);

CREATE TABLE IF NOT EXISTS cells (
    sheet_id   INTEGER NOT NULL REFERENCES sheets(id),
    row_id     INTEGER NOT NULL REFERENCES sheet_rows(id),
    col_name   TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('integer', 'formula')),
    int_value  INTEGER,
    computed_value INTEGER,
    error      TEXT CHECK (error IS NULL OR error IN ('#REF', '#CYCLE')),
    PRIMARY KEY (sheet_id, row_id, col_name)
);
-- Range sums aggregate through this index without scanning blank rows.
CREATE INDEX IF NOT EXISTS idx_cells_members
    ON cells(sheet_id, col_name, row_id);

CREATE TABLE IF NOT EXISTS formulas (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_id INTEGER NOT NULL REFERENCES sheets(id),
    row_id   INTEGER NOT NULL REFERENCES sheet_rows(id),
    col_name TEXT NOT NULL,
    UNIQUE (sheet_id, row_id, col_name)
);

CREATE TABLE IF NOT EXISTS formula_terms (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    formula_id INTEGER NOT NULL REFERENCES formulas(id) ON DELETE CASCADE,
    term_index INTEGER NOT NULL,
    term_type  TEXT NOT NULL CHECK (term_type IN ('integer', 'cell', 'sum')),
    int_value  INTEGER,
    ref_row_id INTEGER REFERENCES sheet_rows(id),
    -- Column referenced by a cell/sum term (NULL for integer terms).
    term_col   TEXT,
    UNIQUE (formula_id, term_index)
);

CREATE TABLE IF NOT EXISTS formula_sum_ranges (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    term_id    INTEGER NOT NULL REFERENCES formula_terms(id) ON DELETE CASCADE,
    id_lo      INTEGER NOT NULL,
    id_hi      INTEGER NOT NULL
);
-- Why intervals are an exact (not approximate) representation:
-- every interval is merged from the contiguous row identities selected when
-- the formula was created, so each id inside [id_lo, id_hi] is a captured
-- member. Sheet row ids come from AUTOINCREMENT and are never reused, hence a
-- row inserted later always has an id larger than every captured bound and can
-- never fall inside an old interval. A deleted member keeps its id inside the
-- interval but loses its cell (and is skipped during aggregation); it is also
-- detectable via the sheet_rows tombstone flag. Range storage therefore never
-- expands one row per member - a 100k-row range is just a handful of rows.
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """Open a connection with sane durability / concurrency settings."""
    path = db_path or DB_PATH
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path: str | None = None) -> None:
    """Create the schema. Safe to call repeatedly."""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def write_lock() -> threading.RLock:
    """Process-wide lock serialising mutating batches.

    SQLite itself serialises writers, but holding the lock around the whole
    read-modify-write batch keeps revision checks simple and deterministic.
    """
    return _write_lock
