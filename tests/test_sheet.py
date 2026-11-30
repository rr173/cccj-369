"""Behavioural tests for the quotation sheet service."""
from __future__ import annotations


def create_sheet(client, columns=("price", "qty", "total"), blank_rows=4):
    resp = client.post(
        "/sheets",
        json={"columns": list(columns), "blank_rows": blank_rows},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def batch(client, sheet_id, revision, edits):
    resp = client.post(
        f"/sheets/{sheet_id}/batch",
        json={"base_revision": revision, "edits": edits},
    )
    return resp


def cell(client, sheet_id, row, column):
    resp = client.get(
        f"/sheets/{sheet_id}/cells",
        params={"column": column, "from_row": row, "to_row": row},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["rows"][0]["cells"][column]


# --------------------------------------------------------------------------
# sheet lifecycle and basic reads
# --------------------------------------------------------------------------
def test_create_sheet_with_blank_rows_and_read_metadata(client):
    info = create_sheet(client, blank_rows=3)
    assert info["revision"] == 1
    assert info["row_count"] == 3
    assert info["columns"] == ["price", "qty", "total"]

    resp = client.get(f"/sheets/{info['id']}")
    assert resp.json()["row_count"] == 3


def test_blank_cell_reads_as_zero_with_no_stored_row(client):
    info = create_sheet(client, blank_rows=2)
    payload = cell(client, info["id"], 2, "price")
    assert payload == {"raw": None, "value": 0, "error": None}


def test_integer_write_clear_and_unknown_column(client):
    info = create_sheet(client, blank_rows=2)
    resp = batch(client, info["id"], 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 42},
    ])
    assert resp.status_code == 200, resp.text
    assert resp.json()["revision"] == 2
    assert cell(client, info["id"], 1, "price")["value"] == 42

    resp = batch(client, info["id"], 2, [
        {"op": "clear_cell", "row": 1, "column": "price"},
    ])
    assert resp.status_code == 200
    assert cell(client, info["id"], 1, "price")["value"] == 0

    bad = batch(client, info["id"], 3, [
        {"op": "set_integer", "row": 1, "column": "nope", "value": 1},
    ])
    assert bad.status_code == 422


# --------------------------------------------------------------------------
# formula evaluation
# --------------------------------------------------------------------------
def test_formula_integers_cells_sums_and_blanks_as_zero(client):
    info = create_sheet(client, blank_rows=5)
    sid = info["id"]
    resp = batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 10},
        {"op": "set_integer", "row": 2, "column": "price", "value": 20},
        # row 3 price intentionally blank -> must count as zero
        {"op": "set_integer", "row": 4, "column": "price", "value": 30},
        {"op": "set_formula", "row": 5, "column": "price",
         "formula": {"terms": [
             {"type": "integer", "value": 5},
             {"type": "cell", "column": "price", "row": 1},
             {"type": "sum", "column": "price",
              "from_row": 1, "to_row": 4},
         ]}},
    ])
    assert resp.status_code == 200, resp.text
    # 5 + 10 + (10 + 20 + 0 + 30) = 75
    assert cell(client, sid, 5, "price")["value"] == 75

    # Filling the previously blank cell must take part in the sum.
    resp = batch(client, sid, 2, [
        {"op": "set_integer", "row": 3, "column": "price", "value": 7},
    ])
    assert resp.status_code == 200
    assert cell(client, sid, 5, "price")["value"] == 82


def test_formula_references_follow_moved_rows(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 99},
        {"op": "set_formula", "row": 4, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2}]}},
    ])
    assert cell(client, sid, 4, "price")["value"] == 99

    # Move the referenced row (old row 2) to the end. Formula must follow it.
    # position is expressed in the pre-move layout: position 4 lands the
    # single-row block at the end of the remaining three rows.
    resp = batch(client, sid, 2, [
        {"op": "move_rows", "from_row": 2, "to_row": 2, "position": 4},
    ])
    assert resp.status_code == 200, resp.text
    detail = cell(client, sid, 3, "price")  # formula now sits at row 3
    assert detail["value"] == 99
    ref = detail["raw"]["formula"]["terms"][0]["references"]
    assert ref["current_row"] == 4
    assert ref["deleted"] is False
    assert cell(client, sid, 4, "price")["value"] == 99


def test_sum_splits_when_members_move_and_new_rows_are_excluded(client):
    info = create_sheet(client, blank_rows=6)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 2},
        {"op": "set_integer", "row": 3, "column": "price", "value": 3},
        {"op": "set_formula", "row": 6, "column": "price",
         "formula": {"terms": [
             {"type": "sum", "column": "price",
              "from_row": 1, "to_row": 3}]}},
    ])
    assert cell(client, sid, 6, "price")["value"] == 6

    # Insert a blank row at position 2: it must NOT join the old sum range.
    resp = batch(client, sid, 2, [
        {"op": "insert_rows", "position": 2, "count": 1},
    ])
    assert resp.status_code == 200
    assert cell(client, sid, 7, "price")["value"] == 6
    segments = (
        cell(client, sid, 7, "price")["raw"]["formula"]["terms"][0]["segments"]
    )
    # The captured rows now sit at positions 1, 3, 4 -> two visible segments.
    assert segments == [
        {"column": "price", "from_row": 1, "to_row": 1},
        {"column": "price", "from_row": 3, "to_row": 4},
    ]

    # Writing into the newly inserted row still does not affect the sum.
    batch(client, sid, 3, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 500},
    ])
    assert cell(client, sid, 7, "price")["value"] == 6

    # A second insertion between members splits it into three segments.
    batch(client, sid, 4, [
        {"op": "insert_rows", "position": 4, "count": 1},
    ])
    detail = cell(client, sid, 8, "price")
    assert detail["value"] == 6
    assert len(detail["raw"]["formula"]["terms"][0]["segments"]) == 3


def test_delete_makes_cell_ref_permanent_ref_even_if_reused(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 11},
        {"op": "set_formula", "row": 4, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2}]}},
    ])
    assert cell(client, sid, 4, "price")["value"] == 11

    # Delete row 2: the reference is permanently broken.
    resp = batch(client, sid, 2, [
        {"op": "delete_rows", "from_row": 2, "to_row": 2},
    ])
    assert resp.status_code == 200
    detail = cell(client, sid, 3, "price")
    assert detail["error"] == "#REF"
    assert detail["value"] is None
    assert detail["raw"]["formula"]["terms"][0]["references"]["deleted"] is True

    # A brand-new row taking the same line number must not heal the reference.
    batch(client, sid, 3, [
        {"op": "insert_rows", "position": 2, "count": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 22},
    ])
    detail = cell(client, sid, 4, "price")
    assert detail["error"] == "#REF"


def test_sum_drops_deleted_members_and_is_zero_when_all_deleted(client):
    info = create_sheet(client, blank_rows=6)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 2},
        {"op": "set_integer", "row": 3, "column": "price", "value": 3},
        {"op": "set_formula", "row": 5, "column": "price",
         "formula": {"terms": [
             {"type": "sum", "column": "price",
              "from_row": 1, "to_row": 3}]}},
        {"op": "set_formula", "row": 6, "column": "qty",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 5}]}},
    ])
    # Deleting one member removes only that row from the sum: 1 + 3 = 4.
    # A sum never goes #REF because of a deleted member.
    batch(client, sid, 2, [
        {"op": "delete_rows", "from_row": 2, "to_row": 2},
    ])
    assert cell(client, sid, 4, "price")["error"] is None
    assert cell(client, sid, 4, "price")["value"] == 4
    # The dependent cell reference reads the sum's value normally.
    assert cell(client, sid, 5, "qty")["value"] == 4

    # A fresh range on rows that still exist sums only alive members.
    batch(client, sid, 3, [
        {"op": "set_formula", "row": 1, "column": "qty",
         "formula": {"terms": [
             {"type": "sum", "column": "price",
              "from_row": 1, "to_row": 2}]}},
    ])
    # alive members are old rows 1 and 3 (values 1 and 3)
    assert cell(client, sid, 1, "qty")["value"] == 4

    # Build a single-member range, then delete that only member: the sum
    # drops it and evaluates to zero rather than #REF.
    batch(client, sid, 4, [
        {"op": "set_formula", "row": 2, "column": "qty",
         "formula": {"terms": [
             {"type": "sum", "column": "price", "from_row": 1, "to_row": 1}]}},
    ])
    assert cell(client, sid, 2, "qty")["value"] == 1
    batch(client, sid, 5, [
        {"op": "delete_rows", "from_row": 1, "to_row": 1},
    ])
    detail = cell(client, sid, 1, "qty")
    assert detail["error"] is None
    assert detail["value"] == 0
    # The read model still reports the deleted member for transparency.
    assert detail["raw"]["formula"]["terms"][0]["deleted_member_rows"] == 1


def test_sum_propagates_ref_from_a_live_erroring_member_formula(client):
    info = create_sheet(client, blank_rows=5)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 10},
        # Row 2 is a formula that will later carry #REF.
        {"op": "set_formula", "row": 2, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1}]}},
        {"op": "set_integer", "row": 3, "column": "price", "value": 7},
        {"op": "set_formula", "row": 5, "column": "qty",
         "formula": {"terms": [
             {"type": "sum", "column": "price",
              "from_row": 1, "to_row": 3}]}},
    ])
    # 10 + 10 + 7
    assert cell(client, sid, 5, "qty")["value"] == 27
    # Make the row-2 formula reference a deleted row: it is alive but #REF,
    # and that error propagates into the sum that includes it.
    batch(client, sid, 2, [
        {"op": "set_formula", "row": 2, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 4}]}},
        {"op": "delete_rows", "from_row": 4, "to_row": 4},
    ])
    assert cell(client, sid, 4, "qty")["error"] == "#REF"


def test_sum_over_existing_but_empty_rows_is_zero(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_formula", "row": 4, "column": "price",
         "formula": {"terms": [
             {"type": "sum", "column": "price",
              "from_row": 1, "to_row": 3}]}},
    ])
    detail = cell(client, sid, 4, "price")
    assert detail["error"] is None
    assert detail["value"] == 0
    # Filling a member later takes part in the calculation.
    batch(client, sid, 2, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 8},
    ])
    assert cell(client, sid, 4, "price")["value"] == 8


# --------------------------------------------------------------------------
# cycles
# --------------------------------------------------------------------------
def test_cycle_detection_takes_precedence_over_ref_and_breaks(client):
    info = create_sheet(client, blank_rows=5)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2}]}},
        {"op": "set_formula", "row": 2, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1}]}},
        {"op": "set_formula", "row": 3, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1}]}},
    ])
    for row in (1, 2, 3):
        assert cell(client, sid, row, "price")["error"] == "#CYCLE"

    # Add a #REF onto one cyclic formula: #CYCLE still wins.
    batch(client, sid, 2, [
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2},
             {"type": "cell", "column": "qty", "row": 5}]}},
        {"op": "delete_rows", "from_row": 5, "to_row": 5},
    ])
    assert cell(client, sid, 1, "price")["error"] == "#CYCLE"
    # The former dependent row 3 is still in the cycle closure.
    assert cell(client, sid, 3, "price")["error"] == "#CYCLE"

    # Break the cycle: ordinary evaluation resumes, now exposing #REF.
    batch(client, sid, 3, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 7},
    ])
    assert cell(client, sid, 1, "price")["error"] == "#REF"
    assert cell(client, sid, 2, "price")["value"] == 7
    assert cell(client, sid, 3, "price")["error"] == "#REF"


def test_self_referential_formula_is_a_cycle(client):
    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1}]}},
    ])
    assert cell(client, sid, 1, "price")["error"] == "#CYCLE"


# --------------------------------------------------------------------------
# batch semantics
# --------------------------------------------------------------------------
def test_batch_rolls_back_on_illegal_later_step(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    before = client.get(f"/sheets/{sid}").json()
    resp = batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 1},
        {"op": "insert_rows", "position": 2, "count": 1},
        {"op": "set_integer", "row": 99, "column": "price", "value": 2},
    ])
    assert resp.status_code == 422
    after = client.get(f"/sheets/{sid}").json()
    assert after == before  # nothing applied, revision unchanged
    assert cell(client, sid, 1, "price")["value"] == 0


def test_coordinates_are_interpreted_after_each_preceding_step(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    # Insert one row, then write into the brand-new row using post-step coords.
    resp = batch(client, sid, 1, [
        {"op": "insert_rows", "position": 2, "count": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 55},
    ])
    assert resp.status_code == 200, resp.text
    assert cell(client, sid, 2, "price")["value"] == 55
    assert client.get(f"/sheets/{sid}").json()["row_count"] == 4


def test_stale_revision_is_rejected_and_writes_nothing(client):
    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    assert batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 1},
    ]).status_code == 200
    stale = batch(client, sid, 1, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 2},
    ])
    assert stale.status_code == 409
    assert cell(client, sid, 2, "price")["value"] == 0


def test_move_block_reorder_and_layout_visibility(client):
    info = create_sheet(client, blank_rows=5)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 2},
        {"op": "set_integer", "row": 3, "column": "price", "value": 3},
        {"op": "set_integer", "row": 4, "column": "price", "value": 4},
        {"op": "set_integer", "row": 5, "column": "price", "value": 5},
    ])
    resp = batch(client, sid, 2, [
        {"op": "move_rows", "from_row": 1, "to_row": 2, "position": 4},
    ])
    assert resp.status_code == 200
    data = client.get(
        f"/sheets/{sid}/cells",
        params={"column": "price", "from_row": 1, "to_row": 5},
    ).json()
    values = [r["cells"]["price"]["value"] for r in data["rows"]]
    assert values == [3, 4, 1, 2, 5]

    # Illegal move target must fail.
    bad = batch(client, sid, 3, [
        {"op": "move_rows", "from_row": 1, "to_row": 1, "position": 99},
    ])
    assert bad.status_code == 422


def test_persistence_across_reopened_connection(client, tmp_path):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 13},
        {"op": "set_formula", "row": 4, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1}]}},
        {"op": "delete_rows", "from_row": 2, "to_row": 2},
    ])
    # Simulate a service restart by rebuilding the app against the same file.
    client.__exit__(None, None, None)
    from fastapi.testclient import TestClient
    from app import config, db, main

    db.init_db(config.DB_PATH)
    new_client = TestClient(main.app)
    revived = new_client.get(f"/sheets/{sid}").json()
    assert revived["row_count"] == 3
    assert revived["revision"] == 2
    assert cell(new_client, sid, 3, "price")["value"] == 13


def test_range_query_and_formula_wire_detail(client):
    info = create_sheet(client, blank_rows=3, columns=("price", "qty"))
    sid = info["id"]
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 10},
        {"op": "set_integer", "row": 2, "column": "price", "value": 20},
        {"op": "set_formula", "row": 3, "column": "qty",
         "formula": {"terms": [
             {"type": "integer", "value": 1},
             {"type": "sum", "column": "price",
              "from_row": 1, "to_row": 2},
         ]}},
    ])
    resp = client.post(
        f"/sheets/{sid}/cells/query",
        json={"from_row": 1, "to_row": 3},
    )
    assert resp.status_code == 200
    rows = resp.json()["rows"]
    assert len(rows) == 3
    formula_cell = rows[2]["cells"]["qty"]
    assert formula_cell["value"] == 31
    terms = formula_cell["raw"]["formula"]["terms"]
    assert terms[0] == {"type": "integer", "value": 1}
    assert terms[1]["segments"] == [
        {"column": "price", "from_row": 1, "to_row": 2}
    ]
    assert terms[1]["deleted_member_rows"] == 0


def test_invalid_formula_payloads_are_rejected(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    # empty term list
    resp = batch(client, sid, 1, [
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": []}},
    ])
    assert resp.status_code == 422
    # backwards sum range
    resp = batch(client, sid, 1, [
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": [
             {"type": "sum", "column": "price",
              "from_row": 3, "to_row": 1}]}},
    ])
    assert resp.status_code == 422
    # reference to non-existent row
    resp = batch(client, sid, 1, [
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 99}]}},
    ])
    assert resp.status_code == 422
