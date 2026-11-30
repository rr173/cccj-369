"""Performance and concurrency requirements.

These tests guard the two non-functional promises in the specification:

* a 100k-row sheet where nearly all cells are empty stays manageable and
  large-range sums do not scan blank rows;
* readers only ever observe whole-batch states and revision conflicts are
  enforced under concurrent writers.
"""
from __future__ import annotations

import threading
import time


def create_sheet(client, columns=("price", "qty"), blank_rows=0):
    resp = client.post(
        "/sheets",
        json={"columns": list(columns), "blank_rows": blank_rows},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_100k_row_sheet_with_sparse_cells_and_large_range_sums(client):
    n_rows = 100_000
    info = create_sheet(client, blank_rows=n_rows)
    sid = info["id"]

    # Sparse writes: only a handful of cells among 100k rows.
    sparse_edits = []
    expected_total = 0
    for row, value in ((1, 7), (25_000, 13), (60_000, 19), (99_999, 23)):
        sparse_edits.append({
            "op": "set_integer", "row": row, "column": "price", "value": value,
        })
        expected_total += value
    # Two independent whole-column summary formulas.
    sparse_edits.append({
        "op": "set_formula", "row": n_rows, "column": "qty",
        "formula": {"terms": [
            {"type": "sum", "column": "price",
             "from_row": 1, "to_row": n_rows - 1}]},
    })
    sparse_edits.append({
        "op": "set_formula", "row": n_rows - 1, "column": "qty",
        "formula": {"terms": [
            {"type": "sum", "column": "price",
             "from_row": 1, "to_row": n_rows - 2}]},
    })

    started = time.perf_counter()
    resp = client.post(
        f"/sheets/{sid}/batch",
        json={"base_revision": 1, "edits": sparse_edits},
    )
    elapsed = time.perf_counter() - started
    assert resp.status_code == 200, resp.text
    # Generous ceiling; the work is O(written cells + formulas), not O(rows).
    assert elapsed < 15.0, f"sparse batch took {elapsed:.1f}s"

    # Range storage stays interval-compact even though it spans 100k rows.
    import sqlite3

    from app import config

    conn = sqlite3.connect(config.DB_PATH)
    interval_count = conn.execute(
        """
        SELECT COUNT(*) FROM formula_sum_ranges r
        JOIN formula_terms t ON t.id = r.term_id
        JOIN formulas f ON f.id = t.formula_id
        WHERE f.sheet_id=?
        """,
        (sid,),
    ).fetchone()[0]
    assert interval_count <= 4  # at most two intervals per large range
    # Range references must never be expanded one row per member: even though
    # the two ranges together capture ~200k row selections, only a handful of
    # interval rows are stored.
    total_ref_rows = conn.execute(
        "SELECT COUNT(*) FROM formula_sum_ranges"
    ).fetchone()[0]
    assert total_ref_rows < 10
    # No per-member dependency table exists.
    table_names = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert "formula_sum_members" not in table_names
    conn.close()

    # The computed totals must equal the sparse contributions (no blanks
    # probed, empty cells treated as zero).
    resp = client.get(
        f"/sheets/{sid}/cells",
        params={"column": "qty", "from_row": n_rows - 1, "to_row": n_rows},
    )
    rows = resp.json()["rows"]
    assert rows[1]["cells"]["qty"]["value"] == expected_total
    # Second range excludes the last sparse value at row 99,999.
    assert rows[0]["cells"]["qty"]["value"] == expected_total - 23

    # Reading a small window must stay fast regardless of total sheet size.
    started = time.perf_counter()
    resp = client.get(
        f"/sheets/{sid}/cells",
        params={"column": "price", "from_row": 50_000, "to_row": 50_010},
    )
    elapsed = time.perf_counter() - started
    assert resp.status_code == 200
    assert all(
        cell["value"] == 0 for cell in resp.json()["rows"][0]["cells"].values()
    )
    assert elapsed < 2.0


def test_insert_into_middle_of_100k_range_keeps_old_sum_exclusive(client):
    n_rows = 100_000
    info = create_sheet(client, blank_rows=n_rows)
    sid = info["id"]
    client.post(
        f"/sheets/{sid}/batch",
        json={"base_revision": 1, "edits": [
            {"op": "set_integer", "row": 1, "column": "price", "value": 100},
            {"op": "set_formula", "row": n_rows, "column": "qty",
             "formula": {"terms": [
                 {"type": "sum", "column": "price",
                  "from_row": 1, "to_row": n_rows - 1}]}},
        ]},
    )
    # Insert right in the middle and write into the new row; it must not join.
    resp = client.post(
        f"/sheets/{sid}/batch",
        json={"base_revision": 2, "edits": [
            {"op": "insert_rows", "position": 50_000, "count": 1},
            {"op": "set_integer", "row": 50_000, "column": "price",
             "value": 9_999},
        ]},
    )
    assert resp.status_code == 200, resp.text
    resp = client.get(
        f"/sheets/{sid}/cells",
        params={"column": "qty", "from_row": n_rows + 1, "to_row": n_rows + 1},
    )
    assert resp.json()["rows"][0]["cells"]["qty"]["value"] == 100


def test_concurrent_writers_first_wins_and_reads_are_complete(client):
    info = create_sheet(client, blank_rows=10)
    sid = info["id"]
    barrier = threading.Barrier(2)
    outcomes: list[int] = []

    def writer(value: int) -> None:
        barrier.wait()
        resp = client.post(
            f"/sheets/{sid}/batch",
            json={"base_revision": 1, "edits": [
                {"op": "set_integer", "row": 1, "column": "price",
                 "value": value},
            ]},
        )
        outcomes.append(resp.status_code)

    t1 = threading.Thread(target=writer, args=(11,))
    t2 = threading.Thread(target=writer, args=(22,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(outcomes) == [200, 409]
    final = client.get(f"/sheets/{sid}").json()
    assert final["revision"] == 2
    # Exactly one writer's value is visible - never a torn/merged state.
    resp = client.get(
        f"/sheets/{sid}/cells",
        params={"column": "price", "from_row": 1, "to_row": 1},
    )
    assert resp.json()["rows"][0]["cells"]["price"]["value"] in (11, 22)


def test_reader_never_sees_partial_batch(client):
    info = create_sheet(client, blank_rows=50)
    sid = info["id"]
    stop = threading.Event()
    seen_revisions: set[int] = set()

    def reader() -> None:
        while not stop.is_set():
            data = client.get(f"/sheets/{sid}").json()
            seen_revisions.add(data["revision"])

    thread = threading.Thread(target=reader)
    thread.start()
    for rev in range(1, 11):
        resp = client.post(
            f"/sheets/{sid}/batch",
            json={"base_revision": rev, "edits": [
                {"op": "set_integer", "row": 1, "column": "price",
                 "value": rev},
                {"op": "insert_rows", "position": 1, "count": 2},
                {"op": "delete_rows", "from_row": 2, "to_row": 3},
            ]},
        )
        assert resp.status_code == 200, resp.text
    stop.set()
    thread.join()
    # Readers only ever observed committed revision numbers (whole states).
    assert seen_revisions.issubset(set(range(1, 12)))
