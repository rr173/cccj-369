"""Quotation drafts: private working copies that can be reviewed and merged.

Model
-----
A draft is a full private worksheet (``sheets.kind='draft'``) created as a
copy of the official sheet at one revision. Its rows keep a mapping back to
the official row identity they were copied from; rows created inside the
draft have no origin and get a fresh official identity when published.

Because the draft is a real sheet, editing it uses exactly the same batch
engine as the official sheet (insert / delete / move / integers / clear /
formulas), and its read model exposes layout, formulas and calculated
values. Official endpoints refuse draft sheet ids, and purchase plans keep
reading the official sheet, so a draft is invisible until published.

Merge rules implemented here
----------------------------
* Rows are matched by permanent identity, never by line number, so a row
  that was moved on the official sheet is still the same row.
* Cell content is compared in semantic form: blank / integer / formula
  intent (term order, term type, constants, referenced column and the exact
  selected row identities). A draft cell equal to the base value is treated
  as unchanged by the draft.
* If only one side changed a cell, that side wins. If both changed it to the
  same content, they agree. If both changed it differently, the reviewer
  must choose per cell; publishing without a matching choice conflicts.
* A net-modified original row that the official sheet deleted, or an
  original row the draft deleted while the official sheet still has it, is a
  row-deletion conflict and cannot be forced.
* New draft rows are inserted between the two original rows that surrounded
  them at the draft's base. If those two rows are no longer adjacent in the
  official layout in the same direction (or the head/tail boundary moved),
  the insertion conflicts and cannot be forced.
* Formulas published from a draft keep pointing at the rows selected in the
  draft, including rows inserted by the same publish. Original official
  formulas are never expanded to include new rows, because sum membership is
  stored as captured row-id intervals.
"""
from __future__ import annotations

import json
import sqlite3

from . import recalc, service
from .draft_models import CreateDraftRequest, PublishDraftRequest
from .errors import (
    Conflict,
    MergeConflict,
    NotFound,
    RevisionConflict,
)


def _dump(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _load_draft(conn: sqlite3.Connection, draft_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM quote_drafts WHERE id=?", (draft_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"quote draft {draft_id} not found")
    return row


def _require_open(draft: sqlite3.Row) -> None:
    if draft["status"] != "open":
        raise Conflict(
            f"quote draft {draft['id']} is {draft['status']} and read-only"
        )


# --------------------------------------------------------------------------
# semantic cell content
#
# Canonical form (compared with ``==``):
#   {"kind": "integer", "value": n}
#   {"kind": "formula", "terms": [
#       {"type": "integer", "value": n},
#       {"type": "cell", "column": c, "row_id": id},
#       {"type": "sum", "column": c, "ranges": [[lo, hi], ...]}]}
# Row ids are always expressed in the *draft's* identity space when the
# content is being compared, so base / official / draft snapshots line up.
# --------------------------------------------------------------------------
def _raw_formula(conn: sqlite3.Connection, sheet_id: int, row_id: int,
                 col: str) -> list[dict] | None:
    formula = conn.execute(
        "SELECT id FROM formulas WHERE sheet_id=? AND row_id=? AND col_name=?",
        (sheet_id, row_id, col),
    ).fetchone()
    if formula is None:
        return None
    terms: list[dict] = []
    for tr in conn.execute(
        "SELECT * FROM formula_terms WHERE formula_id=? ORDER BY term_index",
        (formula["id"],),
    ).fetchall():
        if tr["term_type"] == "integer":
            terms.append({"type": "integer", "value": tr["int_value"]})
        elif tr["term_type"] == "cell":
            terms.append({
                "type": "cell",
                "column": tr["term_col"],
                "row_id": tr["ref_row_id"],
            })
        else:
            ranges = [
                [r["id_lo"], r["id_hi"]]
                for r in conn.execute(
                    "SELECT id_lo, id_hi FROM formula_sum_ranges "
                    "WHERE term_id=? ORDER BY id_lo",
                    (tr["id"],),
                ).fetchall()
            ]
            terms.append({
                "type": "sum",
                "column": tr["term_col"],
                "ranges": ranges,
            })
    return terms


def _content_from_terms(terms: list[dict], ref_map,
                        range_map) -> dict:
    """Semantic formula content from parsed terms under an identity mapping."""
    out_terms = []
    for term in terms:
        if term["type"] == "integer":
            out_terms.append(term)
        elif term["type"] == "cell":
            out_terms.append({
                "type": "cell",
                "column": term["column"],
                "row_id": ref_map(term["row_id"]),
            })
        else:
            ranges: list[list] = []
            for lo, hi in term["ranges"]:
                ranges.extend(range_map(lo, hi))
            out_terms.append({
                "type": "sum",
                "column": term["column"],
                "ranges": ranges,
            })
    return {"kind": "formula", "terms": out_terms}


def _identity(value):
    return value


def _identity_range(lo: int, hi: int) -> list[list[int]]:
    return [[lo, hi]]


def _merge_ints(values: list[int]) -> list[list[int]]:
    if not values:
        return []
    values = sorted(set(values))
    out: list[list[int]] = []
    lo = hi = values[0]
    for value in values[1:]:
        if value == hi + 1:
            hi = value
        else:
            out.append([lo, hi])
            lo = hi = value
    out.append([lo, hi])
    return out


# --------------------------------------------------------------------------
# create
# --------------------------------------------------------------------------
def create_draft(conn: sqlite3.Connection, sheet_id: int,
                 req: CreateDraftRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        sheet = service._load_sheet(conn, sheet_id)
        base_revision = req.base_revision
        if base_revision is None:
            base_revision = sheet["revision"]
        if sheet["revision"] != base_revision:
            raise RevisionConflict(
                f"base_revision {base_revision} is stale; "
                f"current revision is {sheet['revision']}"
            )
        columns = json.loads(sheet["columns_json"])
        alive = service._alive_rows(conn, sheet_id)

        # Copy set: every visible row plus every row identity captured by a
        # formula reference or a sum interval. Tombstoned rows inside those
        # captures get a tombstoned copy, so the draft's identity graph is
        # isomorphic to the official one.
        copy_ids = set(alive)
        for tr in conn.execute(
            """
            SELECT t.id AS term_id, t.term_type, t.ref_row_id
            FROM formula_terms t
            JOIN formulas f ON f.id = t.formula_id
            WHERE f.sheet_id=?
            """,
            (sheet_id,),
        ).fetchall():
            if tr["term_type"] == "cell":
                copy_ids.add(tr["ref_row_id"])
            elif tr["term_type"] == "sum":
                for rg in conn.execute(
                    "SELECT id_lo, id_hi FROM formula_sum_ranges "
                    "WHERE term_id=?",
                    (tr["term_id"],),
                ).fetchall():
                    copy_ids.update(range(rg["id_lo"], rg["id_hi"] + 1))

        cur = conn.execute(
            "INSERT INTO sheets (columns_json, revision, kind) "
            "VALUES (?, 1, 'draft')",
            (sheet["columns_json"],),
        )
        draft_sheet_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO quote_drafts "
            "(source_sheet_id, draft_sheet_id, base_revision, status, "
            " base_layout_json) VALUES (?, ?, ?, 'open', ?)",
            (sheet_id, draft_sheet_id, base_revision, "[]"),
        )
        draft_id = cur.lastrowid

        positions = {
            rid: pos for pos, rid in enumerate(alive, start=1)
        }
        mapping: dict[int, int] = {}
        # Allocate draft row identities in ascending origin order. Every row
        # in the copy set is materialised (not just rows with cells), and the
        # allocation order makes origin intervals map to draft intervals.
        for origin in sorted(copy_ids):
            cur = conn.execute(
                "INSERT INTO sheet_rows (sheet_id, position, deleted) "
                "VALUES (?, ?, ?)",
                (draft_sheet_id, positions.get(origin, 0),
                 0 if origin in positions else 1),
            )
            mapping[origin] = cur.lastrowid
        conn.executemany(
            "INSERT INTO quote_draft_rows "
            "(draft_id, draft_row_id, origin_row_id) VALUES (?, ?, ?)",
            [(draft_id, draft_row, origin)
             for origin, draft_row in mapping.items()],
        )
        conn.execute(
            "UPDATE quote_drafts SET base_layout_json=? WHERE id=?",
            (json.dumps(alive), draft_id),
        )

        source_terms = _formula_terms_grouped(conn, sheet_id)

        def copied_range(lo: int, hi: int) -> list[list[int]]:
            # Copy ids were allocated in ascending origin order with nothing
            # interleaved, so a captured interval maps to a contiguous
            # draft-id interval.
            return [[mapping[lo], mapping[hi]]]

        # Copy the visible cells and formulas into the draft.
        base_cell_rows = []
        draft_cell_rows = []
        for cr in conn.execute(
            "SELECT row_id, col_name, kind, int_value FROM cells "
            "WHERE sheet_id=? ORDER BY row_id, col_name",
            (sheet_id,),
        ).fetchall():
            origin = cr["row_id"]
            if origin not in positions:
                continue  # tombstoned rows carry no cells
            draft_row = mapping[origin]
            col = cr["col_name"]
            if cr["kind"] == "integer":
                draft_cell_rows.append(
                    (draft_sheet_id, draft_row, col, "integer",
                     cr["int_value"], None, None)
                )
                content = {"kind": "integer", "value": cr["int_value"]}
            else:
                terms = source_terms[(origin, col)]
                _write_formula_from_raw(
                    conn, draft_sheet_id, draft_row, col, terms,
                    lambda rid: mapping[rid], copied_range,
                )
                content = _content_from_terms(
                    terms, lambda rid: mapping[rid], copied_range
                )
            # Snapshot the base content in draft identity space.
            base_cell_rows.append(
                (draft_id, origin, col, _dump(content))
            )
        conn.executemany(
            "INSERT INTO cells (sheet_id, row_id, col_name, kind, int_value, "
            "computed_value, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            draft_cell_rows,
        )
        conn.executemany(
            "INSERT INTO quote_draft_base_cells "
            "(draft_id, origin_row_id, col_name, content_json) "
            "VALUES (?, ?, ?, ?)",
            base_cell_rows,
        )

        recalc.recalc_sheet(conn, draft_sheet_id)
        conn.execute(
            "UPDATE quote_drafts SET base_layout_json=? WHERE id=?",
            (json.dumps(alive), draft_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return get_draft(conn, draft_id)


def _formula_terms_grouped(conn: sqlite3.Connection,
                           sheet_id: int) -> dict[tuple[int, str], list[dict]]:
    """Parsed formula terms for every formula on a sheet, keyed by cell."""
    out: dict[tuple[int, str], list[dict]] = {}
    for cell in conn.execute(
        "SELECT row_id, col_name FROM formulas WHERE sheet_id=?",
        (sheet_id,),
    ).fetchall():
        out[(cell["row_id"], cell["col_name"])] = _raw_formula(
            conn, sheet_id, cell["row_id"], cell["col_name"]
        ) or []
    return out


def _write_formula_from_raw(conn: sqlite3.Connection, sheet_id: int,
                            row_id: int, col: str, terms: list[dict],
                            ref_map, range_map) -> None:
    cur = conn.execute(
        "INSERT INTO formulas (sheet_id, row_id, col_name) VALUES (?, ?, ?)",
        (sheet_id, row_id, col),
    )
    fid = cur.lastrowid
    for index, term in enumerate(terms):
        if term["type"] == "integer":
            conn.execute(
                "INSERT INTO formula_terms (formula_id, term_index, term_type, "
                "int_value, ref_row_id, term_col) "
                "VALUES (?, ?, 'integer', ?, NULL, NULL)",
                (fid, index, term["value"]),
            )
        elif term["type"] == "cell":
            conn.execute(
                "INSERT INTO formula_terms (formula_id, term_index, term_type, "
                "int_value, ref_row_id, term_col) "
                "VALUES (?, ?, 'cell', NULL, ?, ?)",
                (fid, index, ref_map(term["row_id"]), term["column"]),
            )
        else:
            tcur = conn.execute(
                "INSERT INTO formula_terms (formula_id, term_index, term_type, "
                "int_value, ref_row_id, term_col) "
                "VALUES (?, ?, 'sum', NULL, NULL, ?)",
                (fid, index, term["column"]),
            )
            ranges: list[list[int]] = []
            for lo, hi in term["ranges"]:
                ranges.extend(range_map(lo, hi))
            conn.executemany(
                "INSERT INTO formula_sum_ranges (term_id, id_lo, id_hi) "
                "VALUES (?, ?, ?)",
                [(tcur.lastrowid, lo, hi) for lo, hi in ranges],
            )


# --------------------------------------------------------------------------
# read models
# --------------------------------------------------------------------------
def get_draft(conn: sqlite3.Connection, draft_id: int) -> dict:
    draft = _load_draft(conn, draft_id)
    draft_sheet = service._load_sheet_any(conn, draft["draft_sheet_id"])
    source = service._load_sheet(conn, draft["source_sheet_id"])
    draft_rows = conn.execute(
        "SELECT COUNT(*) AS n FROM sheet_rows "
        "WHERE sheet_id=? AND deleted=0",
        (draft["draft_sheet_id"],),
    ).fetchone()["n"]
    return {
        "id": draft["id"],
        "sheet_id": draft["source_sheet_id"],
        "draft_sheet_id": draft["draft_sheet_id"],
        "base_revision": draft["base_revision"],
        "draft_revision": draft_sheet["revision"],
        "official_revision": source["revision"],
        "status": draft["status"],
        "row_count": draft_rows,
        "columns": json.loads(source["columns_json"]),
        "created_at": draft["created_at"],
        "published_at": draft["published_at"],
        "published_source_revision": draft["published_source_revision"],
        "published_draft_revision": draft["published_draft_revision"],
    }


def list_drafts(conn: sqlite3.Connection, sheet_id: int | None = None,
                status: str | None = None) -> dict:
    clauses: list[str] = []
    params: list = []
    if sheet_id is not None:
        clauses.append("source_sheet_id=?")
        params.append(sheet_id)
    if status is not None:
        clauses.append("status=?")
        params.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        "SELECT id FROM quote_drafts" + where + " ORDER BY id", params
    ).fetchall()
    return {"drafts": [get_draft(conn, r["id"]) for r in rows]}


def draft_layout(conn: sqlite3.Connection, draft_id: int) -> dict:
    draft = _load_draft(conn, draft_id)
    sheet = service._load_sheet_any(conn, draft["draft_sheet_id"])
    mapping = {
        r["draft_row_id"]: r["origin_row_id"]
        for r in conn.execute(
            "SELECT draft_row_id, origin_row_id FROM quote_draft_rows "
            "WHERE draft_id=?",
            (draft_id,),
        ).fetchall()
    }
    alive = service._alive_rows(conn, draft["draft_sheet_id"])
    rows = []
    for pos, draft_row in enumerate(alive, start=1):
        rows.append({
            "row": pos,
            "draft_row_id": draft_row,
            "origin_row_id": mapping.get(draft_row),
            "inserted": draft_row not in mapping,
        })
    return {
        "draft_id": draft_id,
        "draft_sheet_id": draft["draft_sheet_id"],
        "base_revision": draft["base_revision"],
        "draft_revision": sheet["revision"],
        "status": draft["status"],
        "columns": json.loads(sheet["columns_json"]),
        "rows": rows,
    }


def apply_draft_batch(conn: sqlite3.Connection, draft_id: int,
                      req) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        draft = _load_draft(conn, draft_id)
        _require_open(draft)
        sheet = service._load_sheet_any(conn, draft["draft_sheet_id"])
        if sheet["revision"] != req.base_revision:
            raise RevisionConflict(
                f"draft revision {req.base_revision} is stale; current is "
                f"{sheet['revision']}"
            )
        columns = json.loads(sheet["columns_json"])
        service.apply_edits(conn, sheet["id"], columns, list(req.edits))
        conn.execute(
            "UPDATE sheets SET revision=revision+1 WHERE id=?",
            (sheet["id"],),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return get_draft(conn, draft_id)


def read_draft_cells(conn: sqlite3.Connection, draft_id: int,
                     column: str | None, from_row: int, to_row: int) -> dict:
    draft = _load_draft(conn, draft_id)
    payload = service.read_draft_cells(
        conn, draft["draft_sheet_id"], column, from_row, to_row
    )
    payload["draft_id"] = draft_id
    return payload


# --------------------------------------------------------------------------
# merge analysis (shared by preview and publish)
# --------------------------------------------------------------------------
class _Context:
    def __init__(self, conn: sqlite3.Connection, draft: sqlite3.Row,
                 source: sqlite3.Row) -> None:
        self.conn = conn
        self.draft = draft
        self.source = source
        self._layout_cache: dict[int, tuple[list[int], set[int]]] = {}
        self._cells_cache: dict[int, dict] = {}
        self._terms_cache: dict[int, dict] = {}
        self.draft_sheet_id = draft["draft_sheet_id"]
        self.source_sheet_id = source["id"]
        self.columns = json.loads(source["columns_json"])
        self.base_layout = json.loads(draft["base_layout_json"])
        self.rev_map: dict[int, int] = {
            r["draft_row_id"]: r["origin_row_id"]
            for r in conn.execute(
                "SELECT draft_row_id, origin_row_id FROM quote_draft_rows "
                "WHERE draft_id=?",
                (draft["id"],),
            ).fetchall()
        }
        self.origin_to_draft: dict[int, int] = {
            origin: draft_row for draft_row, origin in self.rev_map.items()
        }
        self.draft_alive = service._alive_rows(conn, self.draft_sheet_id)
        self.draft_alive_set = set(self.draft_alive)
        self.official_alive = service._alive_rows(conn, self.source_sheet_id)
        self.official_alive_set = set(self.official_alive)
        self.official_pos = {
            rid: pos for pos, rid in enumerate(self.official_alive, start=1)
        }
        self.base_content: dict[tuple[int, str], dict | None] = {}
        for row in conn.execute(
            "SELECT origin_row_id, col_name, content_json "
            "FROM quote_draft_base_cells WHERE draft_id=?",
            (draft["id"],),
        ).fetchall():
            self.base_content[(row["origin_row_id"], row["col_name"])] = (
                json.loads(row["content_json"])
            )
        # All columns in base order, but only base-snapshot cells that exist
        # there, grouped for fast per-row scans.
        self.base_by_row: dict[int, dict[str, dict | None]] = {}
        for (origin, col), content in self.base_content.items():
            self.base_by_row.setdefault(origin, {})[col] = content

    # -- content readers -------------------------------------------------
    def _layout(self, sheet_id: int) -> tuple[list[int], set[int]]:
        cached = self._layout_cache.get(sheet_id)
        if cached is None:
            alive = service._alive_rows(self.conn, sheet_id)
            cached = (alive, set(alive))
            self._layout_cache[sheet_id] = cached
        return cached

    def _load_cells(self, sheet_id: int) -> dict[tuple[int, str], dict]:
        cached = self._cells_cache.get(sheet_id)
        if cached is None:
            cached = {}
            for row in self.conn.execute(
                "SELECT row_id, col_name, kind, int_value FROM cells "
                "WHERE sheet_id=?",
                (sheet_id,),
            ).fetchall():
                cached[(row["row_id"], row["col_name"])] = row
            self._cells_cache[sheet_id] = cached
        return cached

    def _load_terms(self, sheet_id: int) -> dict[tuple[int, str], list[dict]]:
        cached = self._terms_cache.get(sheet_id)
        if cached is None:
            cached = _formula_terms_grouped(self.conn, sheet_id)
            self._terms_cache[sheet_id] = cached
        return cached

    def _content(self, sheet_id: int, row_id: int, col: str,
                 ref_map, range_map) -> dict | None:
        cells = self._load_cells(sheet_id)
        cell = cells.get((row_id, col))
        if cell is None:
            return None
        if cell["kind"] == "integer":
            return {"kind": "integer", "value": cell["int_value"]}
        terms = self._load_terms(sheet_id).get((row_id, col), [])
        return _content_from_terms(terms, ref_map, range_map)

    def draft_content(self, draft_row: int, col: str) -> dict | None:
        return self._content(
            self.draft_sheet_id, draft_row, col,
            _identity, _identity_range,
        )

    def _official_range_to_draft(self, lo: int, hi: int) -> list[list]:
        stats = self.conn.execute(
            "SELECT COUNT(*) AS n, MIN(draft_row_id) AS mn, "
            "MAX(draft_row_id) AS mx FROM quote_draft_rows "
            "WHERE draft_id=? AND origin_row_id BETWEEN ? AND ?",
            (self.draft["id"], lo, hi),
        ).fetchone()
        if (stats["n"] == hi - lo + 1 and stats["mn"] is not None
                and stats["mx"] - stats["mn"] + 1 == stats["n"]):
            return [[stats["mn"], stats["mx"]]]
        # Partly new / partly removed official capture: its selected identity
        # set cannot equal anything the draft could select.
        return [["official-only", lo, hi]]

    def official_content(self, origin: int, col: str) -> dict | None:
        return self._content(
            self.source_sheet_id, origin, col,
            lambda rid: self.origin_to_draft.get(rid, f"official:{rid}"),
            self._official_range_to_draft,
        )

    # -- merge -----------------------------------------------------------
    def analyse(self) -> dict:
        cell_changes: list[dict] = []
        cell_conflicts: list[dict] = []
        row_conflicts: list[dict] = []

        draft_cells = self._load_cells(self.draft_sheet_id)
        draft_cols_by_row: dict[int, list[str]] = {}
        for (rid, col) in draft_cells:
            draft_cols_by_row.setdefault(rid, []).append(col)
        for origin in self.base_layout:
            draft_row = self.origin_to_draft.get(origin)
            draft_deleted = (
                draft_row is None or draft_row not in self.draft_alive_set
            )
            in_official = origin in self.official_alive_set

            if draft_deleted:
                if in_official:
                    row_conflicts.append({
                        "kind": "draft_deleted_row",
                        "row_id": origin,
                        "detail": "the draft deleted an original row that "
                                  "the official sheet still has",
                    })
                continue

            diffs = []
            draft_cols = set(draft_cols_by_row.get(draft_row, ()))
            base_row = self.base_by_row.get(origin, {})
            for col in self.columns:
                if col not in draft_cols and col not in base_row:
                    continue
                draft = (
                    self.draft_content(draft_row, col)
                    if col in draft_cols else None
                )
                base = base_row.get(col)
                if draft != base:
                    diffs.append((col, base, draft))

            if not in_official:
                if diffs:
                    row_conflicts.append({
                        "kind": "official_deleted_modified_row",
                        "row_id": origin,
                        "columns": [col for col, _b, _d in diffs],
                        "detail": "the official sheet deleted this row but "
                                  "the draft changed it",
                    })
                continue

            for col, base, draft in diffs:
                official = self.official_content(origin, col)
                if official == base:
                    # Only the draft changed it: draft wins.
                    cell_changes.append({
                        "row_id": origin,
                        "column": col,
                        "source": "draft",
                        "before": official,
                        "after": draft,
                    })
                elif official == draft:
                    # Both sides landed on the same content.
                    continue
                else:
                    cell_conflicts.append({
                        "row_id": origin,
                        "column": col,
                        "base": base,
                        "official": official,
                        "draft": draft,
                    })

        inserts, insertion_conflicts = self._analyse_insertions()
        return {
            "cell_changes": cell_changes,
            "cell_conflicts": cell_conflicts,
            "row_conflicts": row_conflicts,
            "inserts": inserts,
            "insertion_conflicts": insertion_conflicts,
        }

    def _analyse_insertions(self) -> tuple[list[dict], list[dict]]:
        inserted_groups: list[list[int]] = []
        current: list[int] = []
        for drow in self.draft_alive:
            if drow in self.rev_map:
                if current:
                    inserted_groups.append(current)
                    current = []
            else:
                current.append(drow)
        if current:
            inserted_groups.append(current)

        base_index = {rid: idx for idx, rid in enumerate(self.base_layout)}
        inserts: list[dict] = []
        conflicts: list[dict] = []
        for group in inserted_groups:
            first_idx = self.draft_alive.index(group[0])
            last_idx = self.draft_alive.index(group[-1])
            prev_origin = next(
                (self.rev_map[d] for d in reversed(self.draft_alive[:first_idx])
                 if d in self.rev_map),
                None,
            )
            next_origin = next(
                (self.rev_map[d] for d in self.draft_alive[last_idx + 1:]
                 if d in self.rev_map),
                None,
            )
            gap = {"after_row_id": prev_origin, "before_row_id": next_origin}
            reason = self._insertion_problem(prev_origin, next_origin,
                                             base_index)
            if reason is not None:
                conflicts.append({
                    "kind": "insertion",
                    "draft_row_ids": list(group),
                    "gap": gap,
                    "reason": reason,
                })
                continue
            slot = self.official_pos[prev_origin] if prev_origin else 0
            rows = []
            for drow in group:
                cells = [
                    {"column": col,
                     "content": self.draft_content(drow, col)}
                    for col in self.columns
                    if self.draft_content(drow, col) is not None
                ]
                rows.append({"draft_row_id": drow, "cells": cells})
            inserts.append({
                "slot": slot,
                "gap": gap,
                "first_index": first_idx,
                "rows": rows,
            })
        inserts.sort(key=lambda group: group["first_index"])
        return inserts, conflicts

    def _insertion_problem(self, prev_origin: int | None,
                           next_origin: int | None,
                           base_index: dict[int, int]) -> str | None:
        if not self.base_layout:
            # Base was empty: only an official sheet that is still empty can
            # receive the draft's new rows.
            if self.official_alive:
                return "base_sheet_was_empty_but_official_is_not"
            return None
        if prev_origin is None:
            if next_origin is None:
                return "no_original_boundary"
            if self.base_layout[0] != next_origin:
                return "head_boundary_changed"
            if next_origin not in self.official_alive_set:
                return "anchor_deleted"
            if self.official_pos[next_origin] != 1:
                return "head_boundary_changed"
            return None
        if next_origin is None:
            if self.base_layout[-1] != prev_origin:
                return "tail_boundary_changed"
            if prev_origin not in self.official_alive_set:
                return "anchor_deleted"
            if self.official_pos[prev_origin] != len(self.official_alive):
                return "tail_boundary_changed"
            return None
        if prev_origin not in self.official_alive_set or \
                next_origin not in self.official_alive_set:
            return "anchor_deleted"
        if base_index.get(prev_origin, -1) >= base_index.get(next_origin, -1):
            return "anchors_out_of_order"
        if base_index[next_origin] != base_index[prev_origin] + 1:
            # The draft moved originals so that two rows that were not
            # adjacent at the base now surround the new rows.
            return "anchors_not_adjacent_at_base"
        if self.official_pos[next_origin] != self.official_pos[prev_origin] + 1:
            return "anchors_no_longer_adjacent"
        return None


def _analyse(conn: sqlite3.Connection, draft: sqlite3.Row) -> dict:
    source = service._load_sheet(conn, draft["source_sheet_id"])
    ctx = _Context(conn, draft, source)
    result = ctx.analyse()
    result["official_revision"] = source["revision"]
    result["draft_revision"] = service._load_sheet_any(
        conn, draft["draft_sheet_id"]
    )["revision"]
    return result


def preview_draft(conn: sqlite3.Connection, draft_id: int) -> dict:
    draft = _load_draft(conn, draft_id)
    analysis = _analyse(conn, draft)
    structural = analysis["row_conflicts"] + analysis["insertion_conflicts"]
    return {
        "draft_id": draft_id,
        "sheet_id": draft["source_sheet_id"],
        "status": draft["status"],
        "base_revision": draft["base_revision"],
        "official_revision": analysis["official_revision"],
        "draft_revision": analysis["draft_revision"],
        "can_publish": draft["status"] == "open" and not structural,
        "requires_resolution": [
            {"row_id": c["row_id"], "column": c["column"]}
            for c in analysis["cell_conflicts"]
        ],
        "changes": {
            "cells": analysis["cell_changes"],
            "inserts": analysis["inserts"],
        },
        "conflicts": {
            "cells": analysis["cell_conflicts"],
            "rows": analysis["row_conflicts"],
            "insertions": analysis["insertion_conflicts"],
        },
    }


# --------------------------------------------------------------------------
# publish
# --------------------------------------------------------------------------
def _raise_merge_conflict(**payload) -> None:
    message = payload.pop("message")
    raise MergeConflict(message, payload)


def publish_draft(conn: sqlite3.Connection, draft_id: int,
                  req: PublishDraftRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        draft = _load_draft(conn, draft_id)
        _require_open(draft)
        source = service._load_sheet(conn, draft["source_sheet_id"])
        if source["revision"] != req.base_revision:
            raise RevisionConflict(
                f"base_revision {req.base_revision} does not match the "
                f"current official revision {source['revision']}"
            )
        draft_sheet = service._load_sheet_any(conn, draft["draft_sheet_id"])
        if draft_sheet["revision"] != req.draft_revision:
            raise RevisionConflict(
                f"draft_revision {req.draft_revision} does not match the "
                f"current draft revision {draft_sheet['revision']}"
            )

        ctx = _Context(conn, draft, source)
        analysis = ctx.analyse()
        if analysis["row_conflicts"] or analysis["insertion_conflicts"]:
            _raise_merge_conflict(
                error="merge_conflict",
                message="row deletion or insertion conflicts cannot be "
                        "force-published",
                rows=analysis["row_conflicts"],
                insertions=analysis["insertion_conflicts"],
            )

        conflicts = {
            (c["row_id"], c["column"]): c
            for c in analysis["cell_conflicts"]
        }
        choices: dict[tuple[int, str], str] = {}
        for resolution in req.resolutions:
            key = (resolution.row_id, resolution.column)
            if key not in conflicts:
                _raise_merge_conflict(
                    error="resolution_mismatch",
                    message="resolution does not match a current conflict",
                    cell={"row_id": resolution.row_id,
                          "column": resolution.column},
                )
            choices[key] = resolution.choice
        missing = sorted(set(conflicts) - set(choices))
        if missing:
            _raise_merge_conflict(
                error="unresolved_conflicts",
                message="every conflicting cell must be resolved",
                unresolved=[{"row_id": r, "column": c} for r, c in missing],
            )

        # ---- create official rows for draft-inserted rows ---------------
        insert_rows: list[dict] = analysis["inserts"]
        new_ids: dict[int, int] = {}
        insert_edits: list[dict] = []
        for group in insert_rows:
            created: list[int] = []
            for _row in group["rows"]:
                cur = conn.execute(
                    "INSERT INTO sheet_rows (sheet_id, position, deleted) "
                    "VALUES (?, 0, 0)",
                    (source["id"],),
                )
                created.append(cur.lastrowid)
            for row, new_id in zip(group["rows"], created):
                new_ids[row["draft_row_id"]] = new_id
            insert_edits.append({
                "slot": group["slot"],
                "gap": group["gap"],
                "draft_row_ids": [r["draft_row_id"] for r in group["rows"]],
                "official_row_ids": created,
            })
        # Several insertion groups can share one official gap; the analysis
        # returns them ordered by their position in the draft, which is the
        # order they must occupy once published. Rebuild positions from that
        # intended order; the raw inserts only created the identities.
        order = _recompute_order(conn, source["id"], analysis["inserts"],
                                 new_ids)
        service._renumber(conn, source["id"], order)

        # ---- resolve every draft row id to an official row id -----------
        tombstones: dict[int, int] = {}

        def resolve(draft_row_id: int) -> int:
            if draft_row_id in new_ids:
                return new_ids[draft_row_id]
            origin = ctx.rev_map.get(draft_row_id)
            if origin is not None:
                return origin
            # A row inserted and later deleted inside the draft: keep the
            # reference dangling under existing deletion rules.
            if draft_row_id not in tombstones:
                cur = conn.execute(
                    "INSERT INTO sheet_rows (sheet_id, position, deleted) "
                    "VALUES (?, 0, 1)",
                    (source["id"],),
                )
                tombstones[draft_row_id] = cur.lastrowid
            return tombstones[draft_row_id]

        def range_map(lo: int, hi: int) -> list[list[int]]:
            ids: list[int] = []
            # Copied (origin-mapped) portion: try a compact interval mapping.
            copied_hi = min(hi, _max_copied(ctx))
            if lo <= copied_hi:
                stats = conn.execute(
                    "SELECT COUNT(*) AS n, MIN(origin_row_id) AS mn, "
                    "MAX(origin_row_id) AS mx FROM quote_draft_rows "
                    "WHERE draft_id=? AND draft_row_id BETWEEN ? AND ?",
                    (draft["id"], lo, copied_hi),
                ).fetchone()
                if (stats["n"] == copied_hi - lo + 1
                        and stats["mx"] - stats["mn"] + 1 == stats["n"]):
                    ids.extend(range(stats["mn"], stats["mx"] + 1))
                else:
                    ids.extend(
                        r["origin_row_id"]
                        for r in conn.execute(
                            "SELECT origin_row_id FROM quote_draft_rows "
                            "WHERE draft_id=? AND draft_row_id BETWEEN ? AND ? "
                            "ORDER BY origin_row_id",
                            (draft["id"], lo, copied_hi),
                        ).fetchall()
                    )
            # Inserted portion (ids allocated after every copied row).
            for drow in range(max(lo, copied_hi + 1), hi + 1):
                ids.append(resolve(drow))
            return _merge_ints(ids)

        # ---- write merged cells -----------------------------------------
        applied_cells: list[dict] = []
        for change in analysis["cell_changes"]:
            _apply_content(conn, source["id"], change["row_id"],
                           change["column"], change["after"], resolve,
                           range_map)
            applied_cells.append({
                "row_id": change["row_id"],
                "column": change["column"],
                "source": "draft",
                "before": change["before"],
                "after": change["after"],
            })
        for key, conflict in conflicts.items():
            if choices[key] != "draft":
                continue
            _apply_content(conn, source["id"], conflict["row_id"],
                           conflict["column"], conflict["draft"], resolve,
                           range_map)
            applied_cells.append({
                "row_id": conflict["row_id"],
                "column": conflict["column"],
                "source": "draft",
                "before": conflict["official"],
                "after": conflict["draft"],
            })
        for group in insert_rows:
            for row in group["rows"]:
                new_id = new_ids[row["draft_row_id"]]
                for cell in row["cells"]:
                    _apply_content(conn, source["id"], new_id,
                                   cell["column"], cell["content"], resolve,
                                   range_map)
                applied_cells.append({
                    "row_id": new_id, "column": None, "source": "inserted",
                })

        recalc.recalc_sheet(conn, source["id"])
        conn.execute(
            "UPDATE sheets SET revision=revision+1 WHERE id=?",
            (source["id"],),
        )
        new_revision = conn.execute(
            "SELECT revision FROM sheets WHERE id=?", (source["id"],)
        ).fetchone()["revision"]
        result = published_payload(
            conn, draft_id,
            applied_cells=applied_cells,
            inserts=insert_edits,
            resolutions=[
                {"row_id": r, "column": c, "choice": choices[(r, c)]}
                for r, c in sorted(choices)
            ],
            official_revision=new_revision,
        )
        conn.execute(
            "UPDATE quote_drafts SET status='published', "
            "published_at=datetime('now'), published_source_revision=?, "
            "published_draft_revision=? WHERE id=?",
            (new_revision, draft_sheet["revision"], draft_id),
        )
        result["published_at"] = conn.execute(
            "SELECT published_at FROM quote_drafts WHERE id=?", (draft_id,)
        ).fetchone()["published_at"]
        result["status"] = "published"
        result["draft_revision"] = draft_sheet["revision"]
        conn.execute(
            "UPDATE quote_drafts SET published_result_json=? WHERE id=?",
            (_dump(result), draft_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return result


def _max_copied(ctx: _Context) -> int:
    row = ctx.conn.execute(
        "SELECT MAX(draft_row_id) AS mx FROM quote_draft_rows WHERE draft_id=?",
        (ctx.draft["id"],),
    ).fetchone()
    return row["mx"] or 0


def _recompute_order(conn: sqlite3.Connection, sheet_id: int,
                     inserts: list[dict], new_ids: dict[int, int]) -> list[int]:
    """Order of official rows after inserting the draft groups.

    ``sheet_rows.position`` values of pre-existing rows are still the current
    contiguous positions; the raw inserts gave new rows temporary positions.
    Walk the original rows in order and splice each insertion group in after
    the original row named by its slot. Groups sharing a gap keep the order
    they have in the draft.
    """
    alive = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM sheet_rows WHERE sheet_id=? AND deleted=0 "
            "ORDER BY position, id",
            (sheet_id,),
        ).fetchall()
    ]
    new_id_set = set(new_ids.values())
    originals = [rid for rid in alive if rid not in new_id_set]
    by_slot: dict[int, list[int]] = {}
    for group in inserts:
        by_slot.setdefault(group["slot"], []).append(
            [new_ids[r["draft_row_id"]] for r in group["rows"]]
        )
    result: list[int] = []
    for slot in range(len(originals) + 1):
        for chunk in by_slot.get(slot, []):
            result.extend(chunk)
        if slot < len(originals):
            result.append(originals[slot])
    return result


def _apply_content(conn: sqlite3.Connection, sheet_id: int, row_id: int,
                   column: str, content: dict | None, resolve, range_map) -> None:
    service._clear_cell(conn, sheet_id, row_id, column)
    if content is None:
        return
    if content["kind"] == "integer":
        conn.execute(
            "INSERT INTO cells (sheet_id, row_id, col_name, kind, int_value, "
            "computed_value, error) VALUES (?, ?, ?, 'integer', ?, NULL, NULL)",
            (sheet_id, row_id, column, content["value"]),
        )
        return
    terms = []
    for term in content["terms"]:
        if term["type"] == "integer":
            terms.append(term)
        elif term["type"] == "cell":
            terms.append({**term, "row_id": resolve(term["row_id"])})
        else:
            ranges: list[list[int]] = []
            for lo, hi in term["ranges"]:
                if isinstance(lo, int):
                    ranges.extend(range_map(lo, hi))
            terms.append({**term, "ranges": ranges})
    _write_formula_from_raw(conn, sheet_id, row_id, column, terms,
                            _identity, _identity_range)


# --------------------------------------------------------------------------
# published view
# --------------------------------------------------------------------------
def _calculated_value(conn: sqlite3.Connection, sheet_id: int, row_id: int,
                      column: str) -> dict:
    """Value / error of one cell, with the same blank semantics as reads."""
    cell = conn.execute(
        "SELECT kind, int_value, computed_value, error FROM cells "
        "WHERE sheet_id=? AND row_id=? AND col_name=?",
        (sheet_id, row_id, column),
    ).fetchone()
    if cell is None:
        return {"value": 0, "error": None}
    if cell["kind"] == "integer":
        return {"value": cell["int_value"], "error": None}
    return {"value": cell["computed_value"], "error": cell["error"]}


def published_payload(conn: sqlite3.Connection, draft_id: int,
                      applied_cells: list[dict] | None = None,
                      inserts: list[dict] | None = None,
                      resolutions: list[dict] | None = None,
                      official_revision: int | None = None) -> dict:
    draft = _load_draft(conn, draft_id)
    if applied_cells is None and draft["published_result_json"]:
        # A previously published draft answers from its stored snapshot, so
        # the reviewed result stays queryable after a restart and even after
        # the official sheet moves on.
        return json.loads(draft["published_result_json"])
    source = service._load_sheet(conn, draft["source_sheet_id"])
    alive = service._alive_rows(conn, source["id"])
    layout = [
        {"row": pos, "row_id": rid}
        for pos, rid in enumerate(alive, start=1)
    ]
    # Calculated results for every cell touched by this publish, read back
    # from the committed official sheet.
    recalculated = []
    seen: set[tuple[int, str]] = set()
    for cell in applied_cells or []:
        if cell["column"] is None:
            # Inserted row: expose every calculated cell on the new row.
            targets = [
                (cell["row_id"], cr["col_name"])
                for cr in conn.execute(
                    "SELECT col_name FROM cells WHERE sheet_id=? AND row_id=?",
                    (source["id"], cell["row_id"]),
                ).fetchall()
            ]
        else:
            targets = [(cell["row_id"], cell["column"])]
        for key in targets:
            if key in seen:
                continue
            seen.add(key)
            recalculated.append({
                "row_id": key[0],
                "column": key[1],
                **_calculated_value(conn, source["id"], key[0], key[1]),
            })
    return {
        "draft_id": draft_id,
        "sheet_id": source["id"],
        "status": draft["status"],
        "base_revision": draft["base_revision"],
        "draft_revision": draft["published_draft_revision"],
        "official_revision": (official_revision
                              if official_revision is not None
                              else source["revision"]),
        "applied": {
            "cells": applied_cells or [],
            "inserts": inserts or [],
            "resolutions": resolutions or [],
        },
        "layout": layout,
        "recalculated": recalculated,
        "published_at": draft["published_at"],
    }
