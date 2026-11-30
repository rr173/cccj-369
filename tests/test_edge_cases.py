"""Additional edge-case semantics."""
from __future__ import annotations


def create_sheet(client, columns=("price", "qty", "total"), blank_rows=4):
    resp = client.post(
        "/sheets",
        json={"columns": list(columns), "blank_rows": blank_rows},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def batch(client, sheet_id, revision, edits):
    return client.post(
        f"/sheets/{sheet_id}/batch",
        json={"base_revision": revision, "edits": edits},
    )


def cell(client, sheet_id, row, column):
    resp = client.get(
        f"/sheets/{sheet_id}/cells",
        params={"column": column, "from_row": row, "to_row": row},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["rows"][0]["cells"][column]


def test_cross_column_references_and_multi_interval_sum(client):
    info = create_sheet(client, blank_rows=6)
    sid = info["id"]
    # Build a sum over rows 1..4, then move row 2 far away so the captured
    # row-id set is no longer a single interval at creation of later ranges.
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 2},
        {"op": "set_integer", "row": 3, "column": "price", "value": 3},
        {"op": "set_integer", "row": 4, "column": "price", "value": 4},
        {"op": "set_formula", "row": 5, "column": "total",
         "formula": {"terms": [
             {"type": "sum", "column": "price",
              "from_row": 1, "to_row": 4},
             {"type": "cell", "column": "qty", "row": 1}]}},
        {"op": "set_integer", "row": 1, "column": "qty", "value": 100},
    ])
    # 1+2+3+4 + 100
    assert cell(client, sid, 5, "total")["value"] == 110

    # Move row 2 to the end: the original sum's members split positionally.
    batch(client, sid, 2, [
        {"op": "move_rows", "from_row": 2, "to_row": 2, "position": 6},
    ])
    detail = cell(client, sid, 4, "total")
    assert detail["value"] == 110  # values follow identities
    sum_term = detail["raw"]["formula"]["terms"][0]
    assert sum_term["segments"] == [
        {"column": "price", "from_row": 1, "to_row": 3},
        {"column": "price", "from_row": 6, "to_row": 6},
    ]


def test_replace_integer_with_formula_and_formula_with_integer(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 5},
        {"op": "set_formula", "row": 2, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1}]}},
    ])
    assert cell(client, sid, 2, "price")["value"] == 5

    # Replace row 1 integer with a formula; dependent recomputes.
    batch(client, sid, 2, [
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": [{"type": "integer", "value": 40}]}},
    ])
    assert cell(client, sid, 1, "price")["value"] == 40
    assert cell(client, sid, 2, "price")["value"] == 40

    # Replace the formula at row 1 with a plain integer again.
    batch(client, sid, 3, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 7},
    ])
    payload = cell(client, sid, 1, "price")
    assert payload["raw"]["type"] == "integer"
    assert payload["value"] == 7
    assert cell(client, sid, 2, "price")["value"] == 7


def test_reference_deleted_inside_same_batch_is_ref(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 9},
    ])
    # Delete row 1, then create a formula referencing the (new) row 1. The
    # new row 1 is the former row 2 and is alive, so this is a genuine
    # self-referential cycle, not a dangling reference.
    resp = batch(client, sid, 2, [
        {"op": "delete_rows", "from_row": 1, "to_row": 1},
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1}]}},
    ])
    assert resp.status_code == 200, resp.text
    assert cell(client, sid, 1, "price")["error"] == "#CYCLE"

    # A formula pointing at the deleted row identity itself (via a surviving
    # reference created before the deletion) stays permanently #REF.
    batch(client, sid, 3, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 1},
        {"op": "set_formula", "row": 3, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2}]}},
    ])
    assert cell(client, sid, 3, "price")["value"] == 1
    resp = batch(client, sid, 4, [
        {"op": "delete_rows", "from_row": 2, "to_row": 2},
    ])
    assert resp.status_code == 200
    # Formula row shifts from 3 to 2 and its reference is now a tombstone.
    assert cell(client, sid, 2, "price")["error"] == "#REF"


def test_delete_contiguous_block_and_formula_dependent_ref(client):
    info = create_sheet(client, blank_rows=6)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 2},
        {"op": "set_integer", "row": 3, "column": "price", "value": 3},
        {"op": "set_formula", "row": 6, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2},
             {"type": "cell", "column": "price", "row": 3}]}},
    ])
    assert cell(client, sid, 6, "price")["value"] == 5
    batch(client, sid, 2, [
        {"op": "delete_rows", "from_row": 2, "to_row": 3},
    ])
    assert cell(client, sid, 4, "price")["error"] == "#REF"
    # Row count reflects the deletion; positions compact with no gaps.
    meta = client.get(f"/sheets/{sid}").json()
    assert meta["row_count"] == 4


def test_cycle_breaks_after_replacing_one_node_with_integer(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2}]}},
        {"op": "set_formula", "row": 2, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1},
             {"type": "integer", "value": 1}]}},
        {"op": "set_formula", "row": 3, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2}]}},
    ])
    assert all(
        cell(client, sid, r, "price")["error"] == "#CYCLE" for r in (1, 2, 3)
    )
    batch(client, sid, 2, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 8},
    ])
    # Row 2 = row1 + 1 = 9; row 3 = row2 = 9.
    assert cell(client, sid, 2, "price")["value"] == 9
    assert cell(client, sid, 3, "price")["value"] == 9


def test_404_for_unknown_sheet(client):
    resp = client.get("/sheets/9999")
    assert resp.status_code == 404
    resp = client.post(
        "/sheets/9999/batch",
        json={"base_revision": 1, "edits": [
            {"op": "set_integer", "row": 1, "column": "x", "value": 1},
        ]},
    )
    assert resp.status_code == 404


def test_insertion_at_end_and_renumbering(client):
    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    resp = batch(client, sid, 1, [
        {"op": "insert_rows", "position": 3, "count": 2},
    ])
    assert resp.status_code == 200
    assert client.get(f"/sheets/{sid}").json()["row_count"] == 4
    bad = batch(client, sid, 2, [
        {"op": "insert_rows", "position": 99, "count": 1},
    ])
    assert bad.status_code == 422


def test_sum_includes_formula_members_and_propagates_their_errors(client):
    info = create_sheet(client, blank_rows=5)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 10},
        # row 2 is a formula member inside the later sum range
        {"op": "set_formula", "row": 2, "column": "price",
         "formula": {"terms": [
             {"type": "integer", "value": 5},
             {"type": "cell", "column": "price", "row": 1}]}},
        {"op": "set_integer", "row": 3, "column": "price", "value": 7},
        {"op": "set_formula", "row": 5, "column": "qty",
         "formula": {"terms": [
             {"type": "sum", "column": "price",
              "from_row": 1, "to_row": 3}]}},
    ])
    # 10 (int) + 15 (formula = 5+10) + 7 (int) = 32
    assert cell(client, sid, 5, "qty")["value"] == 32

    # Break row 2 with a #REF: the sum that contains it must propagate #REF.
    batch(client, sid, 2, [
        {"op": "set_formula", "row": 2, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 4}]}},
        {"op": "delete_rows", "from_row": 4, "to_row": 4},
    ])
    assert cell(client, sid, 4, "qty")["error"] == "#REF"
