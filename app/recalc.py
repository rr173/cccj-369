"""Formula evaluation engine.

The engine runs inside the edit transaction, after layout / cell writes have
been applied but before the transaction commits. It recomputes every formula
on a sheet from the current layout, so no incremental dependency state can
drift.

Error rules (see the service specification):

* a cell reference whose row was deleted -> permanent ``#REF``, even if a new
  row later occupies the same line number;
* a sum simply drops deleted member rows (an all-deleted range sums to zero);
  it goes ``#REF`` only when an *alive* member formula itself errors;
* formulas on a dependency cycle, and formulas depending on one, ->
  ``#CYCLE``, which takes precedence over that formula's own ``#REF``;
* otherwise ``#REF`` propagates through the dependency graph;
* blank (never written) cells evaluate as zero.

Performance notes:

* a captured range is stored as a handful of compact row-id intervals
  (``formula_sum_ranges``) which exactly equal the selected membership;
  dependency storage is never expanded per row and never scanned row by row;
* integer range aggregation runs as one indexed SQLite interval join that
  touches only cells which actually exist, and formula members are reached
  through sparse per-column indexes with binary search, so long blank
  stretches are never probed.
"""
from __future__ import annotations

import bisect
import sqlite3

from .errors import InvalidBatch

REF_ERROR = "#REF"
CYCLE_ERROR = "#CYCLE"
SQLITE_MAX_INT = 2**63 - 1
SQLITE_MIN_INT = -(2**63)


def tarjan_scc(nodes: list[int], adj: dict[int, list[int]]) -> list[list[int]]:
    """Iterative Tarjan so deep dependency chains cannot hit recursion limits."""
    index: dict[int, int] = {}
    low: dict[int, int] = {}
    on_stack: set[int] = set()
    stack: list[int] = []
    sccs: list[list[int]] = []
    counter = 0

    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work: list[tuple[int, int]] = [(root, 0)]
        while work:
            v, cursor = work[-1]
            neighbours = adj[v]
            if cursor < len(neighbours):
                w = neighbours[cursor]
                work[-1] = (v, cursor + 1)
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, 0))
                elif w in on_stack:
                    if index[w] < low[v]:
                        low[v] = index[w]
            else:
                work.pop()
                if work:
                    parent = work[-1][0]
                    if low[v] < low[parent]:
                        low[parent] = low[v]
                if low[v] == index[v]:
                    component: list[int] = []
                    while True:
                        w = stack.pop()
                        on_stack.discard(w)
                        component.append(w)
                        if w == v:
                            break
                    sccs.append(component)
    return sccs


def recalc_sheet(conn: sqlite3.Connection, sheet_id: int) -> None:
    """Recompute every formula result and refresh formula rows in ``cells``."""
    formula_rows = conn.execute(
        "SELECT id, row_id, col_name FROM formulas WHERE sheet_id=? ORDER BY id",
        (sheet_id,),
    ).fetchall()

    # Formula cells are a projection of the formula tables: drop all current
    # formula results and re-insert them from the freshly evaluated state.
    conn.execute(
        "DELETE FROM cells WHERE sheet_id=? AND kind='formula'", (sheet_id,)
    )
    if not formula_rows:
        return

    fid_by_cell: dict[tuple[int, str], int] = {}
    meta: dict[int, tuple[int, str]] = {}
    nodes: list[int] = []
    deleted_row_ids = {
        r["id"]
        for r in conn.execute(
            "SELECT id FROM sheet_rows WHERE sheet_id=? AND deleted=1",
            (sheet_id,),
        ).fetchall()
    }
    for row in formula_rows:
        fid = row["id"]
        nodes.append(fid)
        meta[fid] = (row["row_id"], row["col_name"])
        # Formulas on tombstoned rows are orphans: kept (with their parsed
        # references) for #REF reporting, but excluded from the dependency
        # graph so a dead self-reference cannot fake a cycle.
        if row["row_id"] not in deleted_row_ids:
            fid_by_cell[(row["row_id"], row["col_name"])] = fid

    term_rows = conn.execute(
        """
        SELECT t.formula_id AS fid, t.term_index, t.term_type, t.int_value,
               t.ref_row_id, t.term_col, t.id AS term_id,
               r.deleted AS ref_deleted
        FROM formula_terms t
        JOIN formulas f ON f.id = t.formula_id
        LEFT JOIN sheet_rows r ON r.id = t.ref_row_id
        WHERE f.sheet_id=?
        ORDER BY t.formula_id, t.term_index
        """,
        (sheet_id,),
    ).fetchall()
    terms: dict[int, list[sqlite3.Row]] = {fid: [] for fid in nodes}
    for tr in term_rows:
        terms[tr["fid"]].append(tr)

    range_rows = conn.execute(
        """
        SELECT t.id AS term_id, t.formula_id AS fid, s.id_lo, s.id_hi
        FROM formula_sum_ranges s
        JOIN formula_terms t ON t.id = s.term_id
        JOIN formulas f ON f.id = t.formula_id
        WHERE f.sheet_id=?
        """,
        (sheet_id,),
    ).fetchall()
    # Compact intervals ARE the exact captured membership: each interval was
    # merged from contiguous selected row ids at creation time, and later rows
    # (larger AUTOINCREMENT ids) can never land inside them. A few interval
    # rows can therefore represent a 100k-row range with no per-row expansion.
    ranges_by_term: dict[int, list[tuple[int, int]]] = {}
    for rr in range_rows:
        ranges_by_term.setdefault(rr["term_id"], []).append(
            (rr["id_lo"], rr["id_hi"])
        )

    # ---- sparse structures ---------------------------------------------
    cell_rows = conn.execute(
        "SELECT row_id, col_name, kind, int_value, computed_value, error "
        "FROM cells WHERE sheet_id=?",
        (sheet_id,),
    ).fetchall()
    cell_map: dict[tuple[int, str], sqlite3.Row] = {}
    for cr in cell_rows:
        cell_map[(cr["row_id"], cr["col_name"])] = cr

    formula_ids_by_col: dict[str, list[tuple[int, int]]] = {}
    for fid, (row_id, col) in meta.items():
        if row_id in deleted_row_ids:
            continue
        formula_ids_by_col.setdefault(col, []).append((row_id, fid))
    for col in formula_ids_by_col:
        formula_ids_by_col[col].sort()

    # ---- dependency graph -----------------------------------------------
    adj: dict[int, list[int]] = {fid: [] for fid in nodes}
    reverse: dict[int, list[int]] = {fid: [] for fid in nodes}
    ref_bases: set[int] = set()

    def add_edge(src: int, dst: int) -> None:
        adj[src].append(dst)
        reverse[dst].append(src)

    for fid in nodes:
        for tr in terms[fid]:
            if tr["term_type"] == "cell":
                if tr["ref_deleted"]:
                    ref_bases.add(fid)
                    continue
                # Resolve against the *referenced* column (term_col), not the
                # formula's own column.
                target = fid_by_cell.get((tr["ref_row_id"], tr["term_col"]))
                if target is not None:
                    add_edge(fid, target)
            elif tr["term_type"] == "sum":
                # A deleted member row simply contributes nothing (no cell);
                # it never makes the sum itself #REF. Only an alive member
                # formula that itself errors propagates an error, via the
                # dependency edges below.
                #
                # Edges reach only captured member formulas: binary search over
                # the sparse per-column formula index within each interval.
                # Blank stretches are never probed.
                candidates = formula_ids_by_col.get(tr["term_col"], [])
                candidate_ids = [rid for rid, _ in candidates]
                for lo, hi in ranges_by_term.get(tr["term_id"], []):
                    start = bisect.bisect_left(candidate_ids, lo)
                    end = bisect.bisect_right(candidate_ids, hi)
                    for k in range(start, end):
                        add_edge(fid, candidates[k][1])

    # ---- cycles (iterative Tarjan) --------------------------------------
    cycle_nodes: set[int] = set()
    for component in tarjan_scc(nodes, adj):
        if len(component) > 1:
            cycle_nodes.update(component)
        else:
            only = component[0]
            if only in adj[only]:
                cycle_nodes.add(only)

    # #CYCLE closure over forward dependencies, done before any #REF work
    # so cycle precedence holds even when a cyclic formula also has #REF.
    cycle_closure: set[int] = set()
    queue = list(cycle_nodes)
    while queue:
        fid = queue.pop()
        if fid in cycle_closure:
            continue
        cycle_closure.add(fid)
        for dependent in reverse[fid]:
            if dependent not in cycle_closure:
                queue.append(dependent)

    # ---- #REF propagation among non-cycle nodes -------------------------
    ref_status: dict[int, bool] = {}
    queue = []
    for fid in nodes:
        if fid in cycle_closure:
            continue
        if fid in ref_bases:
            ref_status[fid] = True
            queue.append(fid)
    while queue:
        fid = queue.pop(0)
        for dependent in reverse[fid]:
            if dependent in cycle_closure:
                continue
            if not ref_status.get(dependent):
                ref_status[dependent] = True
                queue.append(dependent)

    # ---- topological order for the remaining nodes ----------------------
    # Edges point from a formula to the formula it depends on, so evaluate a
    # node once all of its outgoing dependencies have been evaluated.
    remaining = [fid for fid in nodes if fid not in cycle_closure]
    remaining_set = set(remaining)
    pending_deps = {
        fid: sum(1 for dst in adj[fid] if dst in remaining_set)
        for fid in remaining
    }
    ready = [fid for fid, count in pending_deps.items() if count == 0]
    order: list[int] = []
    while ready:
        fid = ready.pop()
        order.append(fid)
        for dependent in reverse[fid]:
            if dependent not in remaining_set:
                continue
            pending_deps[dependent] -= 1
            if pending_deps[dependent] == 0:
                ready.append(dependent)
    # Nodes reachable from a cycle were already removed, so `order` covers
    # every remaining node; an assertion guards against logic regressions.
    assert len(order) == len(remaining)

    # ---- evaluate -------------------------------------------------------
    # Formula values produced during this run. Dependents must read values
    # from here rather than from `cell_map`, whose formula rows were deleted
    # at the start of the recalculation and are only re-inserted at the end.
    results: dict[int, tuple[int | None, str | None]] = {}
    for fid in cycle_closure:
        results[fid] = (None, CYCLE_ERROR)

    def formula_value_at(row_id: int, col: str) -> int | None:
        """In-memory value of a formula cell, or None if it is not a formula."""
        target_fid = fid_by_cell.get((row_id, col))
        if target_fid is None:
            return None
        value, error = results.get(target_fid, (None, None))
        if error is not None:
            return None
        return value or 0

    def cell_numeric(row_id: int, col: str) -> int:
        """Numeric value of an existing cell; blanks read as zero."""
        formula_value = formula_value_at(row_id, col)
        if formula_value is not None:
            return formula_value
        cr = cell_map.get((row_id, col))
        if cr is None or cr["kind"] == "formula":
            return 0
        return cr["int_value"]

    # Precompute the integer-cell contribution of every sum term in one
    # indexed query. The join restricts work to integer cells whose row id lies
    # inside a captured interval, so blank stretches and rows inserted after
    # the range was defined are never touched. Deleted members have no cells
    # and drop out automatically; an all-deleted range aggregates to zero.
    integer_sum_by_term: dict[int, int] = {}
    for row in conn.execute(
        """
        SELECT s.term_id AS term_id,
               COALESCE(SUM(c.int_value), 0) AS total
        FROM formula_sum_ranges s
        JOIN formula_terms t ON t.id = s.term_id
        JOIN formulas f ON f.id = t.formula_id
        LEFT JOIN cells c
               ON c.row_id BETWEEN s.id_lo AND s.id_hi
              AND c.col_name = t.term_col
              AND c.sheet_id = f.sheet_id
              AND c.kind = 'integer'
        WHERE f.sheet_id=?
        GROUP BY s.term_id
        """,
        (sheet_id,),
    ).fetchall():
        integer_sum_by_term[row["term_id"]] = row["total"]

    def sum_term_value(term_id: int, col: str) -> int:
        """Integer member total plus the in-memory values of formula members.

        Integer aggregation is delegated to SQLite over the interval index;
        formula members (a sparse subset) are reached via binary search.
        """
        total = integer_sum_by_term.get(term_id, 0)
        candidates = formula_ids_by_col.get(col, [])
        candidate_ids = [rid for rid, _ in candidates]
        for lo, hi in ranges_by_term.get(term_id, []):
            start = bisect.bisect_left(candidate_ids, lo)
            end = bisect.bisect_right(candidate_ids, hi)
            for k in range(start, end):
                target_fid = candidates[k][1]
                value, error = results[target_fid]
                if error is None:
                    total += value or 0
        return total

    for fid in order:
        if ref_status.get(fid):
            results[fid] = (None, REF_ERROR)
            continue
        total = 0
        for tr in terms[fid]:
            ttype = tr["term_type"]
            if ttype == "integer":
                total += tr["int_value"]
            elif ttype == "cell":
                total += cell_numeric(tr["ref_row_id"], tr["term_col"])
            else:
                total += sum_term_value(tr["term_id"], tr["term_col"])
        if total > SQLITE_MAX_INT or total < SQLITE_MIN_INT:
            # Roll back the whole batch rather than silently overflowing.
            raise InvalidBatch(
                "formula result exceeds signed 64-bit integer range"
            )
        results[fid] = (total, None)

    # ---- write back formula cells ---------------------------------------
    insert_rows = []
    for fid in nodes:
        row_id, col = meta[fid]
        if row_id in deleted_row_ids:
            # Tombstoned rows have no cells; keep the formula row itself for
            # reference history but do not project a value.
            continue
        value, error = results[fid]
        insert_rows.append(
            (sheet_id, row_id, col, "formula", None, value, error)
        )
    conn.executemany(
        "INSERT INTO cells "
        "(sheet_id, row_id, col_name, kind, int_value, computed_value, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        insert_rows,
    )
