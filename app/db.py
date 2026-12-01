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
    -- 'official' sheets are the shared quotations; 'draft' sheets are the
    -- private working copy behind a quote draft. Official endpoints refuse
    -- to serve a draft sheet, so a draft is invisible to the shared table
    -- and to purchase plans until it is published.
    kind        TEXT NOT NULL DEFAULT 'official'
                CHECK (kind IN ('official', 'draft')),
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

-- ---------------------------------------------------------------------------
-- Purchasing plans
-- ---------------------------------------------------------------------------
-- Money is always an integer number of cents. Budget accounts are shared by
-- every plan. A plan line reserves money while undelivered; confirming an
-- order moves exactly that amount from the line's remaining reservation to
-- the account's committed total, so a line's reservation can never be
-- confirmed twice.
CREATE TABLE IF NOT EXISTS budget_accounts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    limit_cents INTEGER NOT NULL CHECK (limit_cents >= 0),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS purchase_plans (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_id       INTEGER NOT NULL REFERENCES sheets(id),
    base_revision  INTEGER NOT NULL,
    amount_column  TEXT NOT NULL,
    -- Bumped by a trigger whenever the sheet revision advances (and by plan
    -- operations themselves), so clients can send it back as an optimistic
    -- concurrency token.
    revision       INTEGER NOT NULL DEFAULT 1,
    status         TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active', 'cancelled')),
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    cancelled_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_plans_sheet ON purchase_plans(sheet_id);
CREATE INDEX IF NOT EXISTS idx_plans_status ON purchase_plans(status);

-- One plan line per selected worksheet row identity (row_id): the same row
-- can appear only once in a plan. Rows are identified by their permanent
-- sheet_rows.id, never by position, so layout edits do not retarget a line.
CREATE TABLE IF NOT EXISTS purchase_plan_lines (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id       INTEGER NOT NULL REFERENCES purchase_plans(id),
    row_id        INTEGER NOT NULL REFERENCES sheet_rows(id),
    account_id    INTEGER NOT NULL REFERENCES budget_accounts(id),
    -- Quoted total (positive cents) at the last reservation.
    quoted_cents  INTEGER NOT NULL CHECK (quoted_cents > 0),
    -- Unordered reservation still held for this line.
    reserved_cents INTEGER NOT NULL DEFAULT 0 CHECK (reserved_cents >= 0),
    -- Sheet revision whose calculated amount column was read for quoted_cents.
    quote_revision INTEGER NOT NULL,
    -- Set when a refresh finds the worksheet row gone. The row identity can
    -- never come back, so the line is historical only; it is kept (with zero
    -- reservation) so its confirmed spend and account stay visible.
    orphaned      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (plan_id, row_id)
);
CREATE INDEX IF NOT EXISTS idx_lines_plan ON purchase_plan_lines(plan_id);
CREATE INDEX IF NOT EXISTS idx_lines_account ON purchase_plan_lines(account_id);

CREATE TABLE IF NOT EXISTS purchase_orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id         INTEGER NOT NULL REFERENCES purchase_plans(id),
    request_id      TEXT NOT NULL,
    request_hash    TEXT NOT NULL,
    -- Normalised original body, kept so a replay can be recognised even if
    -- the worksheet layout has since changed.
    request_json    TEXT NOT NULL,
    -- Plan revision at confirmation time; replayed responses stay identical
    -- even after the plan has advanced.
    plan_revision   INTEGER NOT NULL DEFAULT 0,
    total_cents     INTEGER NOT NULL CHECK (total_cents > 0),
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (plan_id, request_id)
);

CREATE TABLE IF NOT EXISTS purchase_order_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL REFERENCES purchase_orders(id),
    line_id       INTEGER NOT NULL REFERENCES purchase_plan_lines(id),
    -- Row identity and budget account at confirmation time. Committed spend
    -- stays attributed here even if the line is later removed by a refresh.
    row_id        INTEGER NOT NULL,
    account_id    INTEGER NOT NULL REFERENCES budget_accounts(id),
    amount_cents  INTEGER NOT NULL CHECK (amount_cents > 0),
    UNIQUE (order_id, line_id)
);
CREATE INDEX IF NOT EXISTS idx_items_order ON purchase_order_items(order_id);
CREATE INDEX IF NOT EXISTS idx_items_account ON purchase_order_items(account_id);

-- Append-only journal of every state change, used for queries and for
-- reconstructing plan state deterministically after a restart.
CREATE TABLE IF NOT EXISTS purchase_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     INTEGER,
    event_type  TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_audit_plan ON purchase_audit(plan_id, id);

CREATE TABLE IF NOT EXISTS purchasing_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Quotation drafts (review + merge before touching the official sheet)
-- ---------------------------------------------------------------------------
-- A draft is a private, fully-functional sheet (``sheets.kind='draft'``)
-- copied from the official sheet at a base revision. Editing it reuses the
-- normal batch engine, but official endpoints never serve it, so the shared
-- quotation and purchase plans only observe it after it is published.
CREATE TABLE IF NOT EXISTS quote_drafts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    source_sheet_id   INTEGER NOT NULL REFERENCES sheets(id),
    draft_sheet_id    INTEGER NOT NULL REFERENCES sheets(id),
    base_revision     INTEGER NOT NULL,
    status            TEXT NOT NULL DEFAULT 'open'
                      CHECK (status IN ('open', 'published')),
    -- Base layout as a JSON array of official row ids in visible order.
    base_layout_json  TEXT NOT NULL,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    published_at      TEXT,
    -- Official revision produced by the publish (and the draft revision the
    -- reviewer approved), so the published state stays queryable.
    published_source_revision INTEGER,
    published_draft_revision  INTEGER,
    -- Snapshot of what the publish applied, returned by the published view.
    published_result_json     TEXT
);
CREATE INDEX IF NOT EXISTS idx_drafts_source ON quote_drafts(source_sheet_id);
CREATE INDEX IF NOT EXISTS idx_drafts_sheet  ON quote_drafts(draft_sheet_id);

-- Maps every copied draft row back to the official row identity it came from.
-- Rows inserted inside the draft have no entry here and are identified by
-- their draft-local row id.
CREATE TABLE IF NOT EXISTS quote_draft_rows (
    draft_id      INTEGER NOT NULL REFERENCES quote_drafts(id),
    draft_row_id  INTEGER NOT NULL,
    origin_row_id INTEGER NOT NULL REFERENCES sheet_rows(id),
    PRIMARY KEY (draft_id, draft_row_id)
);
CREATE INDEX IF NOT EXISTS idx_draft_rows_origin
    ON quote_draft_rows(draft_id, origin_row_id);

-- Snapshot of every non-blank base cell, in semantic form (formula terms
-- expressed with official row identities and sum intervals). Comparison
-- needs the state the draft started from, which the live official sheet no
-- longer necessarily holds.
CREATE TABLE IF NOT EXISTS quote_draft_base_cells (
    draft_id      INTEGER NOT NULL REFERENCES quote_drafts(id),
    origin_row_id INTEGER NOT NULL,
    col_name      TEXT NOT NULL,
    content_json  TEXT NOT NULL,
    PRIMARY KEY (draft_id, origin_row_id, col_name)
);

-- ---------------------------------------------------------------------------
-- Receipts and invoices against confirmed purchase orders
-- ---------------------------------------------------------------------------
-- The confirmed order items in ``purchase_order_items`` are the authoritative
-- basis for warehouse receipts and invoice approval. Their autoincrement ``id``
-- is the permanent *order detail* identifier (``item_id``) later endpoints
-- reference; items written by earlier builds already have one, so old orders
-- participate without a backfill. Cancelling the plan, reassigning its budget
-- account or deleting the quote row afterwards never changes the confirmed
-- amount recorded there: receipts and invoices read that stored amount, never
-- the live worksheet.
--
-- A warehouse receipt has one positive entry per order item; a return has one
-- positive entry pointing at the acceptance receipt it reduces. Thus a
-- receipt's net (original - cumulative returns) can never go below zero.
CREATE TABLE IF NOT EXISTS receipt_documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES purchase_orders(id),
    receipt_no  TEXT NOT NULL,
    -- 'receipt' = goods accepted, 'return' = goods sent back.
    kind        TEXT NOT NULL CHECK (kind IN ('receipt', 'return')),
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (order_id, receipt_no)
);
CREATE INDEX IF NOT EXISTS idx_receipt_docs_order
    ON receipt_documents(order_id, id);

CREATE TABLE IF NOT EXISTS receipt_entries (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_document_id INTEGER NOT NULL REFERENCES receipt_documents(id),
    item_id             INTEGER NOT NULL REFERENCES purchase_order_items(id),
    kind                TEXT NOT NULL CHECK (kind IN ('receipt', 'return')),
    -- For a return entry: the acceptance receipt it is deducted from.
    return_of_receipt_id INTEGER REFERENCES receipt_entries(id),
    quantity_cents      INTEGER NOT NULL CHECK (quantity_cents > 0),
    created_at          TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (
        (kind = 'receipt' AND return_of_receipt_id IS NULL)
        OR (kind = 'return' AND return_of_receipt_id IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_receipt_entries_item
    ON receipt_entries(item_id, kind, id);
CREATE INDEX IF NOT EXISTS idx_receipt_entries_return_of
    ON receipt_entries(return_of_receipt_id);
CREATE INDEX IF NOT EXISTS idx_receipt_entries_document
    ON receipt_entries(receipt_document_id, id);
-- A receipt document carries one entry per order item at most.
CREATE UNIQUE INDEX IF NOT EXISTS idx_receipt_entries_doc_item
    ON receipt_entries(receipt_document_id, item_id);

-- Invoices are approved by (plan, invoice_no); numbers are never reused. The
-- whole invoice is one document and is approved, voided or paid as a unit.
CREATE TABLE IF NOT EXISTS invoice_documents (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id           INTEGER NOT NULL REFERENCES purchase_orders(id),
    invoice_no         TEXT NOT NULL,
    total_cents        INTEGER NOT NULL CHECK (total_cents > 0),
    -- approved -> paid, or approved -> voided (unpaid only).
    status             TEXT NOT NULL DEFAULT 'approved'
                       CHECK (status IN ('approved', 'paid', 'voided')),
    approved_at        TEXT NOT NULL DEFAULT (datetime('now')),
    voided_at          TEXT,
    paid_at            TEXT,
    payment_request_id TEXT,
    -- Snapshot returned verbatim when the same payment is registered again.
    payment_json       TEXT,
    UNIQUE (order_id, invoice_no),
    UNIQUE (order_id, payment_request_id)
);
CREATE INDEX IF NOT EXISTS idx_invoices_order
    ON invoice_documents(order_id, id);

CREATE TABLE IF NOT EXISTS invoice_lines (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id   INTEGER NOT NULL REFERENCES invoice_documents(id),
    item_id      INTEGER NOT NULL REFERENCES purchase_order_items(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    UNIQUE (invoice_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_invoice_lines_invoice
    ON invoice_lines(invoice_id);
CREATE INDEX IF NOT EXISTS idx_invoice_lines_item
    ON invoice_lines(item_id);

-- The fixed set of receipts the client offered as evidence for an invoice
-- line at approval time. Reallocation of an unpaid invoice may only use these
-- receipts; a later acceptance receipt never silently becomes evidence for an
-- already-approved invoice.
CREATE TABLE IF NOT EXISTS invoice_line_receipts (
    invoice_line_id INTEGER NOT NULL REFERENCES invoice_lines(id),
    receipt_id      INTEGER NOT NULL REFERENCES receipt_entries(id),
    PRIMARY KEY (invoice_line_id, receipt_id)
);
CREATE INDEX IF NOT EXISTS idx_invoice_line_receipts_receipt
    ON invoice_line_receipts(receipt_id);

-- How much of each receipt currently covers each invoice line. ``approved``
-- rows describe unpaid invoices and may be re-assigned while keeping every
-- unpaid invoice fully covered; ``paid`` rows are frozen at payment time and
-- can never be released by a return.
CREATE TABLE IF NOT EXISTS invoice_line_allocations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_line_id INTEGER NOT NULL REFERENCES invoice_lines(id),
    receipt_id      INTEGER NOT NULL REFERENCES receipt_entries(id),
    role            TEXT NOT NULL CHECK (role IN ('approved', 'paid')),
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (invoice_line_id, receipt_id, role)
);
CREATE INDEX IF NOT EXISTS idx_allocations_receipt
    ON invoice_line_allocations(receipt_id, role);
CREATE INDEX IF NOT EXISTS idx_allocations_line
    ON invoice_line_allocations(invoice_line_id, role);

CREATE TABLE IF NOT EXISTS settlement_audit (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER,
    event_type   TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_settlement_audit_order
    ON settlement_audit(order_id, id);

-- Whenever a worksheet batch commits, active plans that track it advance
-- their revision in the same transaction. Concurrency/write serialisation
-- therefore applies to plan operations and sheet edits alike.
CREATE TRIGGER IF NOT EXISTS trg_purchase_plan_sheet_revision
AFTER UPDATE OF revision ON sheets
WHEN NEW.revision <> OLD.revision
BEGIN
    UPDATE purchase_plans
       SET revision = revision + 1
     WHERE sheet_id = NEW.id AND status = 'active';
END;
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


# Additive migrations for databases created by an earlier build. Each entry,
# when the column is missing, is applied with ALTER TABLE.
_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("purchase_plan_lines", "orphaned",
     "ALTER TABLE purchase_plan_lines "
     "ADD COLUMN orphaned INTEGER NOT NULL DEFAULT 0"),
    ("purchase_orders", "request_json",
     "ALTER TABLE purchase_orders "
     "ADD COLUMN request_json TEXT NOT NULL DEFAULT '{}'"),
    ("purchase_orders", "plan_revision",
     "ALTER TABLE purchase_orders "
     "ADD COLUMN plan_revision INTEGER NOT NULL DEFAULT 0"),
    ("sheets", "kind",
     "ALTER TABLE sheets "
     "ADD COLUMN kind TEXT NOT NULL DEFAULT 'official'"),
    ("quote_drafts", "published_result_json",
     "ALTER TABLE quote_drafts ADD COLUMN published_result_json TEXT"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, ddl in _MIGRATIONS:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if exists is None:
            continue
        columns = {
            r["name"]
            for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            conn.execute(ddl)


def init_db(db_path: str | None = None) -> None:
    """Create the schema. Safe to call repeatedly."""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
    finally:
        conn.close()


def write_lock() -> threading.RLock:
    """Process-wide lock serialising sheet batches and plan mutations.

    SQLite itself serialises writers, but holding the lock around the whole
    read-modify-write transaction keeps revision checks simple and makes the
    interleaving of quote edits and plan writes deterministic.
    """
    return _write_lock
