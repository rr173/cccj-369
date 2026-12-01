"""Domain services: sheet lifecycle, batched edits and read models.

All mutating work for one batch happens inside a single ``BEGIN IMMEDIATE``
transaction. If any step fails validation the transaction is rolled back, so
an illegal coordinate in step N leaves the sheet exactly at its prior
revision. Reads use their own snapshot transactions and therefore observe
either the pre-batch or post-batch state, never an intermediate one.
"""
from __future__ import annotations

import json
import sqlite3

from . import recalc
from .errors import InvalidBatch, NotFound, RevisionConflict
from .models import (
    BatchRequest,
    CellTerm,
    ClearCellOp,
    CreateSheetRequest,
    DeleteRowsOp,
    FormulaInput,
    InsertRowsOp,
    IntegerTerm,
    MoveRowsOp,
    SetFormulaOp,
    SetIntegerOp,
    SumTerm,
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _load_sheet(conn: sqlite3.Connection, sheet_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, columns_json, revision, kind FROM sheets WHERE id=?",
        (sheet_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"sheet {sheet_id} not found")
    if row["kind"] != "official":
        # Drafts are private working copies: the shared quotation endpoints
        # must behave as if they did not exist.
        raise NotFound(f"sheet {sheet_id} not found")
    return row


def _load_sheet_any(conn: sqlite3.Connection, sheet_id: int) -> sqlite3.Row:
    """Load a sheet of either kind; used internally by the draft engine."""
    row = conn.execute(
        "SELECT id, columns_json, revision, kind FROM sheets WHERE id=?",
        (sheet_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"sheet {sheet_id} not found")
    return row


def _alive_rows(conn: sqlite3.Connection, sheet_id: int) -> list[int]:
    return [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM sheet_rows "
            "WHERE sheet_id=? AND deleted=0 ORDER BY position",
            (sheet_id,),
        ).fetchall()
    ]


def _merge_intervals(ids: list[int]) -> list[tuple[int, int]]:
    """Compress ordered distinct row ids into inclusive integer-id intervals."""
    if not ids:
        return []
    intervals: list[tuple[int, int]] = []
    lo = hi = ids[0]
    for rid in ids[1:]:
        if rid == hi + 1:
            hi = rid
        else:
            intervals.append((lo, hi))
            lo = hi = rid
    intervals.append((lo, hi))
    return intervals


def _renumber(conn: sqlite3.Connection, sheet_id: int, order: list[int]) -> None:
    """Rebuild 1-based positions for the current alive-row order."""
    conn.executemany(
        "UPDATE sheet_rows SET position=? WHERE id=? AND sheet_id=?",
        [(idx, rid, sheet_id) for idx, rid in enumerate(order, start=1)],
    )


# --------------------------------------------------------------------------
# sheet creation / metadata
# --------------------------------------------------------------------------
def create_sheet(conn: sqlite3.Connection, req: CreateSheetRequest) -> dict:
    cur = conn.execute(
        "INSERT INTO sheets (columns_json, revision) VALUES (?, 1)",
        (json.dumps(req.columns),),
    )
    sheet_id = cur.lastrowid
    if req.blank_rows:
        conn.executemany(
            "INSERT INTO sheet_rows (sheet_id, position, deleted) "
            "VALUES (?, ?, 0)",
            [(sheet_id, pos) for pos in range(1, req.blank_rows + 1)],
        )
    return get_sheet_info(conn, sheet_id)


def get_sheet_info(conn: sqlite3.Connection, sheet_id: int) -> dict:
    row = _load_sheet(conn, sheet_id)
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM sheet_rows WHERE sheet_id=? AND deleted=0",
        (sheet_id,),
    ).fetchone()["n"]
    return {
        "id": row["id"],
        "columns": json.loads(row["columns_json"]),
        "revision": row["revision"],
        "row_count": count,
    }


# --------------------------------------------------------------------------
# batch edits
# --------------------------------------------------------------------------
def _insert_rows(order: list[int], position: int, count: int,
                 sheet_id: int, conn: sqlite3.Connection) -> None:
    # position is the 1-based location the first new row occupies afterwards.
    if not 1 <= position <= len(order) + 1:
        raise InvalidBatch(f"insert position {position} out of range")
    new_ids: list[int] = []
    for _ in range(count):
        cur = conn.execute(
            "INSERT INTO sheet_rows (sheet_id, position, deleted) "
            "VALUES (?, 0, 0)",
            (sheet_id,),
        )
        new_ids.append(cur.lastrowid)
    order[position - 1:position - 1] = new_ids


def _delete_rows(order: list[int], from_row: int, to_row: int,
                 sheet_id: int, conn: sqlite3.Connection) -> None:
    if from_row > to_row:
        raise InvalidBatch("delete from_row must be <= to_row")
    if not 1 <= from_row or to_row > len(order):
        raise InvalidBatch("delete range out of range")
    victims = order[from_row - 1:to_row]
    conn.executemany(
        "UPDATE sheet_rows SET deleted=1 WHERE id=? AND sheet_id=?",
        [(rid, sheet_id) for rid in victims],
    )
    # Their cells disappear; formula references keep pointing at the
    # tombstoned row id and therefore surface permanent #REF errors. Sum
    # intervals still span the id, but aggregation joins only existing cells,
    # so deleted members are dropped automatically and an all-deleted range
    # sums to zero.
    conn.executemany(
        "DELETE FROM cells WHERE row_id=? AND sheet_id=?",
        [(rid, sheet_id) for rid in victims],
    )
    del order[from_row - 1:to_row]


def _move_rows(order: list[int], from_row: int, to_row: int,
               position: int) -> None:
    """Move the block [from_row, to_row] to another location.

    ``position`` is interpreted in the layout *before* this step, using the
    1-based coordinates the client read. The block lands immediately *after*
    the row that originally occupied ``position`` (``position=0`` would mean
    the front, but the API only accepts 1-based targets).
    """
    n = len(order)
    if from_row > to_row:
        raise InvalidBatch("move from_row must be <= to_row")
    if not 1 <= from_row or to_row > n:
        raise InvalidBatch("move source range out of range")
    if not 1 <= position <= n:
        raise InvalidBatch("move target position out of range")
    block = order[from_row - 1:to_row]
    remaining = order[:from_row - 1] + order[to_row:]
    # Destination slot inside the post-removal list. When the target row sits
    # at/after the removed block, its index in the remaining list shifts down.
    # position == n means "after the last row", i.e. move to the end.
    if position < from_row:
        slot = position  # insert after original row `position`
    else:
        slot = position - len(block)
    slot = max(0, min(slot, len(remaining)))
    remaining[slot:slot] = block
    order[:] = remaining


def _check_column(columns: list[str], column: str) -> None:
    if column not in columns:
        raise InvalidBatch(f"unknown column {column!r}")


def _row_id_at(order: list[int], row_number: int) -> int:
    if not 1 <= row_number <= len(order):
        raise InvalidBatch(f"row {row_number} out of range")
    return order[row_number - 1]


def _set_integer(conn: sqlite3.Connection, sheet_id: int, row_id: int,
                 column: str, value: int) -> None:
    conn.execute(
        "DELETE FROM formulas WHERE sheet_id=? AND row_id=? AND col_name=?",
        (sheet_id, row_id, column),
    )
    conn.execute(
        "DELETE FROM cells WHERE sheet_id=? AND row_id=? AND col_name=?",
        (sheet_id, row_id, column),
    )
    conn.execute(
        "INSERT INTO cells "
        "(sheet_id, row_id, col_name, kind, int_value, computed_value, error) "
        "VALUES (?, ?, ?, 'integer', ?, NULL, NULL)",
        (sheet_id, row_id, column, value),
    )


def _clear_cell(conn: sqlite3.Connection, sheet_id: int, row_id: int,
                column: str) -> None:
    conn.execute(
        "DELETE FROM formulas WHERE sheet_id=? AND row_id=? AND col_name=?",
        (sheet_id, row_id, column),
    )
    conn.execute(
        "DELETE FROM cells WHERE sheet_id=? AND row_id=? AND col_name=?",
        (sheet_id, row_id, column),
    )


def _set_formula(conn: sqlite3.Connection, sheet_id: int, row_id: int,
                 column: str, formula: FormulaInput, order: list[int],
                 columns: list[str]) -> None:
    # Remove whatever occupied the cell before (integer or old formula).
    _clear_cell(conn, sheet_id, row_id, column)
    cur = conn.execute(
        "INSERT INTO formulas (sheet_id, row_id, col_name) VALUES (?, ?, ?)",
        (sheet_id, row_id, column),
    )
    formula_id = cur.lastrowid

    for index, term in enumerate(formula.terms):
        if isinstance(term, IntegerTerm):
            conn.execute(
                "INSERT INTO formula_terms "
                "(formula_id, term_index, term_type, int_value, "
                " ref_row_id, term_col) VALUES (?, ?, 'integer', ?, NULL, NULL)",
                (formula_id, index, term.value),
            )
        elif isinstance(term, CellTerm):
            _check_column(columns, term.column)
            ref_row_id = _row_id_at(order, term.row)
            conn.execute(
                "INSERT INTO formula_terms "
                "(formula_id, term_index, term_type, int_value, "
                " ref_row_id, term_col) VALUES (?, ?, 'cell', NULL, ?, ?)",
                (formula_id, index, ref_row_id, term.column),
            )
        elif isinstance(term, SumTerm):
            _check_column(columns, term.column)
            if term.from_row > term.to_row:
                raise InvalidBatch("sum from_row must be <= to_row")
            member_ids = [
                _row_id_at(order, rn)
                for rn in range(term.from_row, term.to_row + 1)
            ]
            intervals = _merge_intervals(sorted(member_ids))
            tcur = conn.execute(
                "INSERT INTO formula_terms "
                "(formula_id, term_index, term_type, int_value, "
                " ref_row_id, term_col) VALUES (?, ?, 'sum', NULL, NULL, ?)",
                (formula_id, index, term.column),
            )
            term_id = tcur.lastrowid
            conn.executemany(
                "INSERT INTO formula_sum_ranges (term_id, id_lo, id_hi) "
                "VALUES (?, ?, ?)",
                [(term_id, lo, hi) for lo, hi in intervals],
            )


def apply_edits(conn: sqlite3.Connection, sheet_id: int,
                columns: list[str], edits: list) -> None:
    """Apply an ordered edit list to a sheet, without revision bookkeeping.

    Callers own the surrounding transaction. The draft engine reuses this so
    a draft has exactly the same edit semantics as the official sheet.
    """
    order = _alive_rows(conn, sheet_id)
    for edit in edits:
        if isinstance(edit, InsertRowsOp):
            _insert_rows(order, edit.position, edit.count,
                         sheet_id, conn)
        elif isinstance(edit, DeleteRowsOp):
            _delete_rows(order, edit.from_row, edit.to_row,
                         sheet_id, conn)
        elif isinstance(edit, MoveRowsOp):
            _move_rows(order, edit.from_row, edit.to_row,
                       edit.position)
        elif isinstance(edit, SetIntegerOp):
            _check_column(columns, edit.column)
            row_id = _row_id_at(order, edit.row)
            _set_integer(conn, sheet_id, row_id, edit.column,
                         edit.value)
        elif isinstance(edit, ClearCellOp):
            _check_column(columns, edit.column)
            row_id = _row_id_at(order, edit.row)
            _clear_cell(conn, sheet_id, row_id, edit.column)
        elif isinstance(edit, SetFormulaOp):
            _check_column(columns, edit.column)
            row_id = _row_id_at(order, edit.row)
            _set_formula(conn, sheet_id, row_id, edit.column,
                         edit.formula, order, columns)
        else:  # pragma: no cover - pydantic guarantees exhaustiveness
            raise InvalidBatch("unknown edit type")
    _renumber(conn, sheet_id, order)
    recalc.recalc_sheet(conn, sheet_id)


def apply_batch(conn: sqlite3.Connection, sheet_id: int,
                req: BatchRequest) -> dict:
    # One immediate transaction covers the whole batch: readers keep their
    # snapshot until commit, and any failure rolls back every step.
    conn.execute("BEGIN IMMEDIATE")
    try:
        sheet = _load_sheet(conn, sheet_id)
        if sheet["revision"] != req.base_revision:
            raise RevisionConflict(
                f"base_revision {req.base_revision} is stale; "
                f"current revision is {sheet['revision']}"
            )
        columns = json.loads(sheet["columns_json"])
        apply_edits(conn, sheet_id, columns, list(req.edits))
        conn.execute(
            "UPDATE sheets SET revision=revision+1 WHERE id=?",
            (sheet_id,),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise

    return get_sheet_info(conn, sheet_id)


# --------------------------------------------------------------------------
# read models
# --------------------------------------------------------------------------
def _formula_detail(conn: sqlite3.Connection, sheet_id: int,
                    row_id: int, col: str,
                    positions: dict[int, int]) -> dict | None:
    formula = conn.execute(
        "SELECT id FROM formulas WHERE sheet_id=? AND row_id=? AND col_name=?",
        (sheet_id, row_id, col),
    ).fetchone()
    if formula is None:
        return None
    fid = formula["id"]
    terms_out = []
    for tr in conn.execute(
        "SELECT * FROM formula_terms WHERE formula_id=? ORDER BY term_index",
        (fid,),
    ).fetchall():
        if tr["term_type"] == "integer":
            terms_out.append({
                "type": "integer",
                "value": tr["int_value"],
            })
        elif tr["term_type"] == "cell":
            deleted = conn.execute(
                "SELECT deleted FROM sheet_rows WHERE id=?",
                (tr["ref_row_id"],),
            ).fetchone()["deleted"]
            terms_out.append({
                "type": "cell",
                "column": tr["term_col"],
                "references": {
                    "row_id": tr["ref_row_id"],
                    "current_row": positions.get(tr["ref_row_id"]),
                    "deleted": bool(deleted),
                },
            })
        else:
            # Project the captured intervals onto current positions. Rows
            # inserted afterwards have ids beyond every interval and are
            # simply absent; gaps between surviving members split one
            # interval into several visible segments.
            ranges = conn.execute(
                "SELECT id_lo, id_hi FROM formula_sum_ranges "
                "WHERE term_id=? ORDER BY id_lo",
                (tr["id"],),
            ).fetchall()
            segments = []
            deleted_members = 0
            for rg in ranges:
                lo, hi = rg["id_lo"], rg["id_hi"]
                alive_members = conn.execute(
                    "SELECT position FROM sheet_rows "
                    "WHERE sheet_id=? AND deleted=0 AND id BETWEEN ? AND ? "
                    "ORDER BY position",
                    (sheet_id, lo, hi),
                ).fetchall()
                positions_here = [r["position"] for r in alive_members]
                if positions_here:
                    seg_start = seg_end = positions_here[0]
                    for pos in positions_here[1:]:
                        if pos == seg_end + 1:
                            seg_end = pos
                        else:
                            segments.append({
                                "column": tr["term_col"],
                                "from_row": seg_start,
                                "to_row": seg_end,
                            })
                            seg_start = seg_end = pos
                    segments.append({
                        "column": tr["term_col"],
                        "from_row": seg_start,
                        "to_row": seg_end,
                    })
                deleted_members += conn.execute(
                    "SELECT COUNT(*) AS n FROM sheet_rows "
                    "WHERE sheet_id=? AND deleted=1 AND id BETWEEN ? AND ?",
                    (sheet_id, lo, hi),
                ).fetchone()["n"]
            terms_out.append({
                "type": "sum",
                "column": tr["term_col"],
                "segments": segments,
                "deleted_member_rows": deleted_members,
            })
    return {"terms": terms_out}


def _cell_payload(conn: sqlite3.Connection, sheet_id: int,
                  row_id: int, col: str,
                  positions: dict[int, int]) -> dict:
    cell = conn.execute(
        "SELECT * FROM cells WHERE sheet_id=? AND row_id=? AND col_name=?",
        (sheet_id, row_id, col),
    ).fetchone()
    if cell is None:
        return {"raw": None, "value": 0, "error": None}
    if cell["kind"] == "integer":
        return {
            "raw": {"type": "integer", "value": cell["int_value"]},
            "value": cell["int_value"],
            "error": None,
        }
    formula = _formula_detail(conn, sheet_id, row_id, col, positions)
    return {
        "raw": {"type": "formula", "formula": formula},
        "value": cell["computed_value"],
        "error": cell["error"],
    }


def read_cells(conn: sqlite3.Connection, sheet_id: int,
               column: str | None, from_row: int, to_row: int,
               columns: list[str]) -> dict:
    sheet = _load_sheet(conn, sheet_id)
    return _read_cells_for(conn, sheet, column, from_row, to_row, columns)


def _read_cells_for(conn: sqlite3.Connection, sheet: sqlite3.Row,
                    column: str | None, from_row: int, to_row: int,
                    columns: list[str]) -> dict:
    sheet_id = sheet["id"]
    alive = _alive_rows(conn, sheet_id)
    if to_row > len(alive):
        raise InvalidBatch(f"to_row {to_row} exceeds row count {len(alive)}")
    if column is not None and column not in columns:
        raise InvalidBatch(f"unknown column {column!r}")
    target_cols = [column] if column else columns
    positions = {rid: idx for idx, rid in enumerate(alive, start=1)}

    rows_out = []
    for rn in range(from_row, to_row + 1):
        row_id = alive[rn - 1]
        entry = {"row": rn, "row_id": row_id, "cells": {}}
        for col in target_cols:
            entry["cells"][col] = _cell_payload(
                conn, sheet_id, row_id, col, positions
            )
        rows_out.append(entry)
    return {
        "sheet_id": sheet_id,
        "revision": sheet["revision"],
        "rows": rows_out,
    }


def read_draft_cells(conn: sqlite3.Connection, draft_sheet_id: int,
                     column: str | None, from_row: int, to_row: int) -> dict:
    """Read model for a draft's private working sheet."""
    sheet = _load_sheet_any(conn, draft_sheet_id)
    if sheet["kind"] != "draft":
        raise NotFound(f"draft sheet {draft_sheet_id} not found")
    columns = json.loads(sheet["columns_json"])
    alive = _alive_rows(conn, sheet["id"])
    if not alive:
        if 1 <= from_row <= to_row:
            # An empty draft still answers a read of its (empty) layout.
            return {"sheet_id": draft_sheet_id,
                    "revision": sheet["revision"], "rows": []}
        raise InvalidBatch("row out of range for an empty draft")
    return _read_cells_for(conn, sheet, column, from_row, to_row, columns)
