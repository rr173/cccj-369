"""Integration tests for quotation drafts, merge preview and publish."""
from __future__ import annotations

import importlib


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


def draft_batch(client, draft_id, revision, edits):
    return client.post(
        f"/drafts/{draft_id}/batch",
        json={"base_revision": revision, "edits": edits},
    )


def ints(client, sid, revision, values, column="price"):
    edits = [
        {"op": "set_integer", "row": row, "column": column, "value": value}
        for row, value in values.items()
    ]
    resp = batch(client, sid, revision, edits)
    assert resp.status_code == 200, resp.text
    return resp.json()["revision"]


def cell(client, sid, row, column):
    resp = client.get(
        f"/sheets/{sid}/cells",
        params={"column": column, "from_row": row, "to_row": row},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["rows"][0]["cells"][column]


def draft_cell(client, did, row, column):
    resp = client.get(
        f"/drafts/{did}/cells",
        params={"column": column, "from_row": row, "to_row": row},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["rows"][0]["cells"][column]


def new_draft(client, sid, base_revision):
    resp = client.post(f"/sheets/{sid}/drafts",
                       json={"base_revision": base_revision})
    assert resp.status_code == 201, resp.text
    return resp.json()


def preview(client, did):
    resp = client.get(f"/drafts/{did}/preview")
    assert resp.status_code == 200, resp.text
    return resp.json()


def publish(client, did, base_revision, draft_revision, resolutions=None):
    return client.post(f"/drafts/{did}/publish", json={
        "base_revision": base_revision,
        "draft_revision": draft_revision,
        "resolutions": resolutions or [],
    })


# --------------------------------------------------------------------------
# draft is a full private working copy
# --------------------------------------------------------------------------
def test_draft_is_hidden_from_official_endpoints(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    ints(client, sid, 1, {1: 100})
    draft = new_draft(client, sid, 2)

    # The draft sheet id must not be readable through official endpoints.
    dsid = draft["draft_sheet_id"]
    assert client.get(f"/sheets/{dsid}").status_code == 404
    assert batch(client, dsid, 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 1},
    ]).status_code == 404

    # Editing the draft leaves the official quotation untouched.
    assert draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 999},
    ]).status_code == 200
    assert cell(client, sid, 1, "price")["value"] == 100


def test_draft_layout_formulas_and_values_are_queryable(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20})
    rev = batch(client, sid, rev, [
        {"op": "set_formula", "row": 3, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1},
             {"type": "cell", "column": "price", "row": 2},
         ]}},
    ]).json()["revision"]
    draft = new_draft(client, sid, rev)

    assert draft_cell(client, draft["id"], 3, "price")["value"] == 30

    layout = client.get(f"/drafts/{draft['id']}/layout").json()
    assert [r["row"] for r in layout["rows"]] == [1, 2, 3, 4]
    assert all(r["inserted"] is False for r in layout["rows"])

    # Fill, clear, change formula and insert blank rows in the draft.
    rev = draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 4, "column": "qty", "value": 7},
        {"op": "clear_cell", "row": 2, "column": "price"},
        {"op": "insert_rows", "position": 2, "count": 1},
    ]).json()["draft_revision"]
    assert rev == 2
    # Row 2 is now the blank inserted row; the old rows shift down one.
    assert draft_cell(client, draft["id"], 2, "price")["value"] == 0
    assert draft_cell(client, draft["id"], 5, "qty")["value"] == 7

    # The formula now sits on row 4 and follows the shift.
    formula = draft_cell(client, draft["id"], 4, "price")["raw"]
    assert formula["type"] == "formula"
    refs = [
        t["references"]["current_row"]
        for t in formula["formula"]["terms"] if t["type"] == "cell"
    ]
    assert refs == [1, 3]


def test_published_draft_is_read_only_and_duplicate_publish_conflicts(client):
    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 5})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 8},
    ])
    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["official_revision"] == rev + 1
    assert body["layout"][1]["row_id"]

    assert draft_batch(client, draft["id"], 2, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 1},
    ]).status_code == 409
    again = publish(client, draft["id"], rev + 1, 2)
    assert again.status_code == 409
    assert cell(client, sid, 2, "price")["value"] == 8


# --------------------------------------------------------------------------
# merge semantics
# --------------------------------------------------------------------------
def test_clean_publish_applies_draft_and_shows_layout_and_values(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20, 3: 30})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 25},
        {"op": "clear_cell", "row": 3, "column": "price"},
    ])
    pv = preview(client, draft["id"])
    assert pv["can_publish"] is True
    assert pv["conflicts"] == {"cells": [], "rows": [], "insertions": []}
    assert {(c["row_id"], c["column"]) for c in pv["changes"]["cells"]} == {
        (2, "price"), (3, "price"),
    }

    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert cell(client, sid, 2, "price")["value"] == 25
    assert cell(client, sid, 3, "price")["value"] == 0
    assert [r["row_id"] for r in body["layout"]] == [1, 2, 3]
    values = {(c["row_id"], c["column"]): c["value"]
              for c in body["recalculated"]}
    assert values[(2, "price")] == 25
    assert body["published_at"]


def test_row_identity_survives_moves_and_merges_disjoint_cells(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20, 3: 30, 4: 40})
    draft = new_draft(client, sid, rev)

    # Official moves row 1 to the end; the draft edits row 1's qty and row 4.
    rev = batch(client, sid, rev, [
        {"op": "move_rows", "from_row": 1, "to_row": 1, "position": 4},
    ]).json()["revision"]
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 1, "column": "qty", "value": 2},
        {"op": "set_integer", "row": 4, "column": "price", "value": 44},
    ])

    pv = preview(client, draft["id"])
    assert pv["conflicts"]["cells"] == []
    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 200, resp.text
    # Both sides' edits survive: official moved row 1 (now row 4), draft set
    # its qty and changed old row 4 (which is now row 3).
    assert cell(client, sid, 4, "price")["value"] == 10
    assert cell(client, sid, 4, "qty")["value"] == 2
    assert cell(client, sid, 3, "price")["value"] == 44


def test_reverting_a_cell_to_base_is_not_a_change(client):
    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 99},
        {"op": "set_integer", "row": 1, "column": "price", "value": 10},
        {"op": "set_integer", "row": 2, "column": "qty", "value": 3},
    ])
    # Official edits the same cell differently: since the draft reverted to
    # base, the draft made no change there, so there is no conflict.
    rev = ints(client, sid, rev, {1: 77})
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["cells"] == []
    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 200, resp.text
    assert cell(client, sid, 1, "price")["value"] == 77
    assert cell(client, sid, 2, "qty")["value"] == 3


def test_same_value_on_both_sides_is_not_a_conflict(client):
    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 1})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 50},
    ])
    rev = ints(client, sid, rev, {1: 50})
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["cells"] == []
    assert publish(client, draft["id"], rev, 2).status_code == 200


def test_conflicting_cells_need_matching_resolution(client):
    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 1, 2: 2})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 10},
        {"op": "set_integer", "row": 2, "column": "price", "value": 20},
    ])
    rev = ints(client, sid, rev, {1: 100, 2: 200})

    pv = preview(client, draft["id"])
    assert {(c["row_id"], c["column"]) for c in pv["conflicts"]["cells"]} == {
        (1, "price"), (2, "price"),
    }
    assert pv["requires_resolution"] == [
        {"row_id": 1, "column": "price"},
        {"row_id": 2, "column": "price"},
    ]
    assert pv["can_publish"] is True
    assert pv["changes"]["cells"] == []

    # No resolutions -> conflict, nothing written.
    assert publish(client, draft["id"], rev, 2).status_code == 409
    assert cell(client, sid, 1, "price")["value"] == 100

    # Resolution for a cell that is not in conflict -> conflict.
    bad = publish(client, draft["id"], rev, 2, [
        {"row_id": 1, "column": "price", "choice": "draft"},
        {"row_id": 2, "column": "price", "choice": "draft"},
        {"row_id": 1, "column": "qty", "choice": "draft"},
    ])
    assert bad.status_code == 409

    # Per-cell choice: keep official on row 1, take draft on row 2.
    ok = publish(client, draft["id"], rev, 2, [
        {"row_id": 1, "column": "price", "choice": "official"},
        {"row_id": 2, "column": "price", "choice": "draft"},
    ])
    assert ok.status_code == 200, ok.text
    assert cell(client, sid, 1, "price")["value"] == 100
    assert cell(client, sid, 2, "price")["value"] == 20


def test_publish_requires_the_reviewed_revisions(client):
    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 1})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 9},
    ])
    stale_official = publish(client, draft["id"], rev + 5, 2)
    assert stale_official.status_code == 409
    stale_draft = publish(client, draft["id"], rev, 1)
    assert stale_draft.status_code == 409
    assert cell(client, sid, 1, "price")["value"] == 1


# --------------------------------------------------------------------------
# row deletion and insertion conflicts
# --------------------------------------------------------------------------
def test_modified_row_deleted_officially_is_a_row_conflict(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20, 3: 30})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 22},
    ])
    rev = batch(client, sid, rev, [
        {"op": "delete_rows", "from_row": 2, "to_row": 2},
    ]).json()["revision"]
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["rows"][0]["kind"] == "official_deleted_modified_row"
    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 409
    assert client.get(f"/sheets/{sid}").json()["row_count"] == 3


def test_unmodified_draft_row_deleted_officially_is_dropped(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20, 3: 30})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 11},
    ])
    rev = batch(client, sid, rev, [
        {"op": "delete_rows", "from_row": 2, "to_row": 2},
    ]).json()["revision"]
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["rows"] == []
    assert publish(client, draft["id"], rev, 2).status_code == 200
    assert client.get(f"/sheets/{sid}").json()["row_count"] == 2


def test_draft_deleting_an_official_row_conflicts(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "delete_rows", "from_row": 2, "to_row": 2},
    ])
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["rows"][0]["kind"] == "draft_deleted_row"
    assert publish(client, draft["id"], rev, 2).status_code == 409


def test_inserted_rows_land_between_their_draft_anchors(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20, 3: 30, 4: 40})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 3, "count": 2},
        {"op": "set_integer", "row": 3, "column": "price", "value": 21},
        {"op": "set_integer", "row": 4, "column": "price", "value": 22},
    ])
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["insertions"] == []
    assert len(pv["changes"]["inserts"]) == 1
    group = pv["changes"]["inserts"][0]
    assert group["gap"] == {"after_row_id": 2, "before_row_id": 3}

    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 200, resp.text
    values = [cell(client, sid, r, "price")["value"] for r in range(1, 7)]
    assert values == [10, 20, 21, 22, 30, 40]
    assert [r["row"] for r in resp.json()["layout"]] == [1, 2, 3, 4, 5, 6]
    # New rows have their own permanent identities, distinct from originals.
    ids = [r["row_id"] for r in resp.json()["layout"]]
    assert len(set(ids)) == 6


def test_insertion_conflicts_when_anchors_split_officially(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20, 3: 30})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 3, "count": 1},
        {"op": "set_integer", "row": 3, "column": "price", "value": 25},
    ])
    # Official moves row 1 between the two anchors (rows 2 and 3).
    rev = batch(client, sid, rev, [
        {"op": "move_rows", "from_row": 1, "to_row": 1, "position": 2},
    ]).json()["revision"]
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["insertions"][0]["reason"] == \
        "anchors_no_longer_adjacent"
    assert pv["can_publish"] is False
    # No resolution can force it.
    assert publish(client, draft["id"], rev, 2).status_code == 409
    assert client.get(f"/sheets/{sid}").json()["row_count"] == 4


def test_insertion_at_draft_head_requires_unchanged_boundary(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20, 3: 30})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 1, "count": 1},
        {"op": "set_integer", "row": 1, "column": "price", "value": 5},
    ])
    # Official adds a row at the very top: the base head boundary moved.
    rev = batch(client, sid, rev, [
        {"op": "insert_rows", "position": 1, "count": 1},
    ]).json()["revision"]
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["insertions"][0]["reason"] == \
        "head_boundary_changed"
    assert publish(client, draft["id"], rev, 2).status_code == 409


def test_insertion_into_empty_base_requires_still_empty_official(client):
    info = create_sheet(client, blank_rows=0)
    sid = info["id"]
    draft = new_draft(client, sid, 1)
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 1, "count": 2},
        {"op": "set_integer", "row": 1, "column": "price", "value": 7},
        {"op": "set_integer", "row": 2, "column": "price", "value": 8},
    ])
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["insertions"] == []
    resp = publish(client, draft["id"], 1, 2)
    assert resp.status_code == 200, resp.text
    assert [cell(client, sid, r, "price")["value"] for r in (1, 2)] == [7, 8]


def test_insertion_into_empty_base_conflicts_if_official_gained_rows(client):
    info = create_sheet(client, blank_rows=0)
    sid = info["id"]
    draft = new_draft(client, sid, 1)
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 1, "count": 1},
    ])
    rev = batch(client, sid, 1, [
        {"op": "insert_rows", "position": 1, "count": 1},
    ]).json()["revision"]
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["insertions"][0]["reason"] == \
        "base_sheet_was_empty_but_official_is_not"
    assert publish(client, draft["id"], rev, 2).status_code == 409


# --------------------------------------------------------------------------
# formulas published from a draft
# --------------------------------------------------------------------------
def test_published_formula_keeps_rows_selected_in_the_draft(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20})
    draft = new_draft(client, sid, rev)
    # Insert a row in the middle, give it a value and make the last row sum
    # the whole draft range including the new row.
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 2, "count": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 5},
        {"op": "set_formula", "row": 4, "column": "price",
         "formula": {"terms": [
             {"type": "sum", "column": "price", "from_row": 1, "to_row": 3},
         ]}},
    ])
    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 200, resp.text
    # Layout: 10, 5, 20, sum(10+5+20)
    values = [cell(client, sid, r, "price")["value"] for r in range(1, 5)]
    assert values == [10, 5, 20, 35]
    # The published formula captures the inserted row's official identity
    # too. Row identities were allocated in draft insertion order, so the
    # captured set is three row ids; the read model splits it into the
    # segments that are currently contiguous.
    formula = cell(client, sid, 4, "price")["raw"]["formula"]
    segments = formula["terms"][0]["segments"]
    captured_rows = sorted(
        {row for seg in segments
         for row in range(seg["from_row"], seg["to_row"] + 1)}
    )
    assert captured_rows == [1, 2, 3]


def test_official_formulas_do_not_grow_when_draft_inserts_rows(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20})
    # Official total captures rows 1..2 exactly.
    rev = batch(client, sid, rev, [
        {"op": "set_formula", "row": 3, "column": "price",
         "formula": {"terms": [
             {"type": "sum", "column": "price", "from_row": 1, "to_row": 2},
         ]}},
    ]).json()["revision"]
    assert cell(client, sid, 3, "price")["value"] == 30

    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 2, "count": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 100},
    ])
    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 200, resp.text
    # 10, 100, 20, total. The official formula still sums only 10 + 20.
    assert [cell(client, sid, r, "price")["value"] for r in range(1, 5)] == \
        [10, 100, 20, 30]


def test_published_reference_to_row_deleted_later_uses_ref_rules(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_formula", "row": 3, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1},
             {"type": "cell", "column": "price", "row": 2},
         ]}},
    ])
    assert publish(client, draft["id"], rev, 2).status_code == 200
    assert cell(client, sid, 3, "price")["value"] == 30
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    # Delete referenced row 1 on the official sheet: permanent #REF.
    rev = batch(client, sid, rev, [
        {"op": "delete_rows", "from_row": 1, "to_row": 1},
    ]).json()["revision"]
    payload = cell(client, sid, 2, "price")
    assert payload["error"] == "#REF"


def test_purchase_plans_keep_using_official_rows_after_publish(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 100, 2: 200, 3: 300})
    acc = client.post("/budget-accounts", json={
        "code": "A", "name": "A", "limit_cents": 10_000,
    }).json()
    plan = client.post("/purchase-plans", json={
        "sheet_id": sid, "base_revision": rev, "amount_column": "price",
        "lines": [{"row": 1, "account_id": acc["id"]}],
    }).json()
    row_id = plan["lines"][0]["row_id"]

    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 1, "count": 1},
        {"op": "set_integer", "row": 1, "column": "price", "value": 999},
    ])
    assert publish(client, draft["id"], rev, 2).status_code == 200

    after = client.get(f"/purchase-plans/{plan['id']}").json()
    line = after["lines"][0]
    assert line["row_id"] == row_id
    assert line["current_row"] == 2  # moved down by the inserted row
    assert line["quoted_total_cents"] == 100

    # The plan can still confirm against the same permanent row identity.
    resp = client.post(f"/purchase-plans/{plan['id']}/orders", json={
        "request_id": "p1",
        "items": [{"row_id": row_id, "amount_cents": 100}],
    })
    assert resp.status_code == 200, resp.text


# --------------------------------------------------------------------------
# durability
# --------------------------------------------------------------------------
def test_draft_and_publish_state_survive_restart(client):
    from fastapi.testclient import TestClient

    from app import config
    from app import db as db_module
    from app import main as main_module

    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 3})
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 4},
    ])
    before = client.get(f"/drafts/{draft['id']}").json()
    assert client.post(f"/drafts/{draft['id']}/publish", json={
        "base_revision": rev, "draft_revision": 2,
    }).status_code == 200

    client.__exit__(None, None, None)
    importlib.reload(db_module)
    importlib.reload(main_module)
    db_module.init_db(config.DB_PATH)
    with TestClient(main_module.app) as restarted:
        after = restarted.get(f"/drafts/{draft['id']}").json()
        assert after["status"] == "published"
        assert after["published_draft_revision"] == before["draft_revision"]
        assert restarted.post(f"/drafts/{draft['id']}/publish", json={
            "base_revision": rev + 1, "draft_revision": 2,
        }).status_code == 409
        published = restarted.get(f"/drafts/{draft['id']}/published").json()
        assert published["official_revision"] == rev + 1
        assert restarted.get(
            f"/sheets/{sid}/cells",
            params={"column": "price", "from_row": 1, "to_row": 2},
        ).json()["rows"][1]["cells"]["price"]["value"] == 4


def test_multiple_insertion_groups_keep_their_draft_order(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20, 3: 30})
    draft = new_draft(client, sid, rev)
    # Two separate inserted groups: one after row 1 and one at the tail.
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 2, "count": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 15},
        {"op": "insert_rows", "position": 5, "count": 1},
        {"op": "set_integer", "row": 5, "column": "price", "value": 35},
    ])
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["insertions"] == []
    assert [g["slot"] for g in pv["changes"]["inserts"]] == [1, 3]
    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 200, resp.text
    values = [cell(client, sid, r, "price")["value"] for r in range(1, 6)]
    assert values == [10, 15, 20, 30, 35]


def test_rows_inserted_inside_the_draft_keep_formula_refs(client):
    info = create_sheet(client, blank_rows=2)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20})
    draft = new_draft(client, sid, rev)
    # Insert two rows and reference the second inserted row from the last row.
    draft_batch(client, draft["id"], 1, [
        {"op": "insert_rows", "position": 1, "count": 2},
        {"op": "set_integer", "row": 1, "column": "price", "value": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 2},
        {"op": "set_formula", "row": 2, "column": "qty",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2},
             {"type": "cell", "column": "price", "row": 4},
         ]}},
    ])
    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 200, resp.text
    values = [cell(client, sid, r, "price")["value"] for r in range(1, 5)]
    assert values == [1, 2, 10, 20]
    # Row 2 (the second inserted row) is referenced by the formula, which
    # also references the original row 20. The published reference resolves
    # to the same inserted row identity.
    formula = cell(client, sid, 2, "qty")["raw"]["formula"]
    refs = [
        t["references"]["current_row"]
        for t in formula["terms"] if t["type"] == "cell"
    ]
    assert refs == [2, 4]
    assert cell(client, sid, 2, "qty")["value"] == 22


# --------------------------------------------------------------------------
# formula-aware comparison
# --------------------------------------------------------------------------
def test_formula_edits_compare_by_structure_and_can_merge(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20})
    rev = batch(client, sid, rev, [
        {"op": "set_formula", "row": 3, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1},
             {"type": "cell", "column": "price", "row": 2},
         ]}},
    ]).json()["revision"]

    # Draft rebuilds the same formula with the terms in a different order
    # but the same meaning? Order is part of the intent, so this is a change;
    # it must be reported as a change, not a silent equality.
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_formula", "row": 3, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2},
             {"type": "cell", "column": "price", "row": 1},
         ]}},
    ])
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["cells"] == []
    assert len(pv["changes"]["cells"]) == 1

    # Official writes the same content as the draft (different term order
    # from base, identical to draft): no conflict.
    rev = batch(client, sid, rev, [
        {"op": "set_formula", "row": 3, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 2},
             {"type": "cell", "column": "price", "row": 1},
         ]}},
    ]).json()["revision"]
    pv = preview(client, draft["id"])
    assert pv["conflicts"]["cells"] == []
    assert publish(client, draft["id"], rev, 2).status_code == 200


def test_formula_sum_membership_difference_is_a_cell_conflict(client):
    info = create_sheet(client, blank_rows=4)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10, 2: 20, 3: 30})
    rev = batch(client, sid, rev, [
        {"op": "set_formula", "row": 4, "column": "price",
         "formula": {"terms": [
             {"type": "sum", "column": "price", "from_row": 1, "to_row": 2},
         ]}},
    ]).json()["revision"]
    draft = new_draft(client, sid, rev)
    draft_batch(client, draft["id"], 1, [
        {"op": "set_formula", "row": 4, "column": "price",
         "formula": {"terms": [
             {"type": "sum", "column": "price", "from_row": 1, "to_row": 3},
         ]}},
    ])
    # Official makes a different structural change to the same formula.
    rev = batch(client, sid, rev, [
        {"op": "set_formula", "row": 4, "column": "price",
         "formula": {"terms": [
             {"type": "integer", "value": 0},
             {"type": "sum", "column": "price", "from_row": 1, "to_row": 2},
         ]}},
    ]).json()["revision"]
    pv = preview(client, draft["id"])
    assert len(pv["conflicts"]["cells"]) == 1
    conflict = pv["conflicts"]["cells"][0]
    assert conflict["draft"]["terms"][0]["ranges"] == [[5, 7]] or \
        conflict["draft"]["terms"][0]["type"] == "sum"
    # Take the draft formula; it sums rows 1..3 = 60.
    resp = publish(client, draft["id"], rev, 2, [
        {"row_id": 4, "column": "price", "choice": "draft"},
    ])
    assert resp.status_code == 200, resp.text
    assert cell(client, sid, 4, "price")["value"] == 60


def test_formula_constants_and_reference_columns_distinguish_content(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 10}, column="price")
    rev = ints(client, sid, rev, {1: 5}, column="qty")
    draft = new_draft(client, sid, rev)
    # Draft references the qty column; official references price. Different
    # intent -> conflict.
    draft_batch(client, draft["id"], 1, [
        {"op": "set_formula", "row": 2, "column": "total",
         "formula": {"terms": [
             {"type": "integer", "value": 1},
             {"type": "cell", "column": "qty", "row": 1},
         ]}},
    ])
    rev = batch(client, sid, rev, [
        {"op": "set_formula", "row": 2, "column": "total",
         "formula": {"terms": [
             {"type": "integer", "value": 1},
             {"type": "cell", "column": "price", "row": 1},
         ]}},
    ]).json()["revision"]
    pv = preview(client, draft["id"])
    assert len(pv["conflicts"]["cells"]) == 1
    assert publish(client, draft["id"], rev, 2).status_code == 409
    resp = publish(client, draft["id"], rev, 2, [
        {"row_id": 2, "column": "total", "choice": "draft"},
    ])
    assert resp.status_code == 200, resp.text
    assert cell(client, sid, 2, "total")["value"] == 6


def test_publish_rolls_back_when_a_formula_overflows(client):
    info = create_sheet(client, blank_rows=3)
    sid = info["id"]
    rev = ints(client, sid, 1, {1: 1, 2: 2})
    draft = new_draft(client, sid, rev)
    # The draft only adds a formula; each side alone evaluates fine.
    draft_batch(client, draft["id"], 1, [
        {"op": "set_formula", "row": 3, "column": "total",
         "formula": {"terms": [
             {"type": "cell", "column": "price", "row": 1},
             {"type": "cell", "column": "price", "row": 2},
         ]}},
    ])
    # Official raises both inputs so the merged recalc overflows 64 bits.
    rev = ints(client, sid, rev, {1: 2**62 + 1, 2: 2**62})
    resp = publish(client, draft["id"], rev, 2)
    assert resp.status_code == 422
    # Nothing was written: official values, layout and draft status intact.
    assert cell(client, sid, 1, "price")["value"] == 2**62 + 1
    assert cell(client, sid, 3, "total")["value"] == 0
    assert client.get(f"/drafts/{draft['id']}").json()["status"] == "open"
