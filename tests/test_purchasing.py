"""Behavioural and concurrency tests for purchasing plans."""
from __future__ import annotations

import sqlite3
import threading

from app import config


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def account(client, code="BUD", limit=1000, name=None):
    resp = client.post(
        "/budget-accounts",
        json={"code": code, "name": name or code, "limit_cents": limit},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def sheet(client, columns=("price", "qty"), blank_rows=5):
    resp = client.post(
        "/sheets", json={"columns": list(columns), "blank_rows": blank_rows}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def batch(client, sheet_id, revision, edits):
    resp = client.post(
        f"/sheets/{sheet_id}/batch",
        json={"base_revision": revision, "edits": edits},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def set_ints(client, sheet_id, revision, values, column="price"):
    return batch(client, sheet_id, revision, [
        {"op": "set_integer", "row": row, "column": column, "value": value}
        for row, value in values.items()
    ])


def make_plan(client, sheet_id, revision, lines, column="price"):
    resp = client.post("/purchase-plans", json={
        "sheet_id": sheet_id,
        "base_revision": revision,
        "amount_column": column,
        "lines": [{"row": row, "account_id": acc} for row, acc in lines],
    })
    return resp


def plan_ok(client, sheet_id, revision, lines, column="price"):
    resp = make_plan(client, sheet_id, revision, lines, column)
    assert resp.status_code == 201, resp.text
    return resp.json()


def order(client, plan_id, request_id, items, **extra):
    body = {
        "request_id": request_id,
        "items": [
            {"row": row, "amount_cents": amount} for row, amount in items
        ],
    }
    body.update(extra)
    return client.post(f"/purchase-plans/{plan_id}/orders", json=body)


def get_plan(client, plan_id):
    resp = client.get(f"/purchase-plans/{plan_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def line_for(plan, row_number):
    for line in plan["lines"]:
        if line["current_row"] == row_number:
            return line
    raise AssertionError(f"no line at row {row_number}")


def db_rows(sql, params=()):
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def assert_budget_invariant():
    """For every account: committed + active reservations <= limit."""
    rows = db_rows(
        """
        SELECT a.id,
               a.limit_cents,
               (SELECT COALESCE(SUM(oi.amount_cents), 0)
                  FROM purchase_order_items oi WHERE oi.account_id = a.id)
                 AS committed,
               (SELECT COALESCE(SUM(l.reserved_cents), 0)
                  FROM purchase_plan_lines l
                  JOIN purchase_plans p ON p.id = l.plan_id
                 WHERE p.status='active' AND l.account_id = a.id)
                 AS reserved
          FROM budget_accounts a
        """
    )
    for row in rows:
        assert row["committed"] + row["reserved"] <= row["limit_cents"], dict(row)


# --------------------------------------------------------------------------
# accounts
# --------------------------------------------------------------------------
def test_account_creation_validation_and_duplicate_code(client):
    created = account(client, "OPS", 5000)
    assert created["limit_cents"] == 5000
    assert created["reserved_cents"] == 0
    assert created["committed_cents"] == 0
    assert created["available_cents"] == 5000

    dup = client.post(
        "/budget-accounts",
        json={"code": "OPS", "name": "x", "limit_cents": 1},
    )
    assert dup.status_code == 409

    negative = client.post(
        "/budget-accounts",
        json={"code": "NEG", "name": "x", "limit_cents": -1},
    )
    assert negative.status_code == 422

    listing = client.get("/budget-accounts").json()["accounts"]
    assert [a["code"] for a in listing] == ["OPS"]
    assert client.get(f"/budget-accounts/{created['id']}").json() == created
    assert client.get("/budget-accounts/999").status_code == 404


# --------------------------------------------------------------------------
# plan creation
# --------------------------------------------------------------------------
def test_plan_uses_calculated_amount_at_referenced_revision(client):
    sid = sheet(client, blank_rows=4)["id"]
    acc = account(client, limit=10_000)["id"]
    # price = qty * 2 + 1; only positive integers may be quoted.
    batch(client, sid, 1, [
        {"op": "set_integer", "row": 1, "column": "qty", "value": 10},
        {"op": "set_integer", "row": 2, "column": "qty", "value": 20},
        {"op": "set_formula", "row": 1, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "qty", "row": 1},
             {"type": "cell", "column": "qty", "row": 1},
             {"type": "integer", "value": 1}]}},
        {"op": "set_formula", "row": 2, "column": "price",
         "formula": {"terms": [
             {"type": "cell", "column": "qty", "row": 2},
             {"type": "cell", "column": "qty", "row": 2},
             {"type": "integer", "value": 1}]}},
        # A negative and a zero value must both be rejected.
        {"op": "set_integer", "row": 3, "column": "price", "value": 0},
        {"op": "set_integer", "row": 4, "column": "price", "value": -5},
    ])
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc)])
    assert line_for(plan, 1)["quoted_total_cents"] == 21
    assert line_for(plan, 2)["quoted_total_cents"] == 41
    assert plan["reserved_cents"] == 62

    for bad_row in (3, 4):
        resp = make_plan(client, sid, 2, [(bad_row, acc)])
        assert resp.status_code == 422, resp.text

    # Stale base revision cannot create a plan.
    stale = make_plan(client, sid, 1, [(1, acc)])
    assert stale.status_code == 409

    # Unknown amount column.
    resp = make_plan(client, sid, 2, [(1, acc)], column="nope")
    assert resp.status_code == 422


def test_same_row_twice_in_a_plan_and_shared_budget(client):
    sid = sheet(client, blank_rows=3)["id"]
    acc = account(client, limit=100)["id"]
    set_ints(client, sid, 1, {1: 60, 2: 60})

    duplicate = client.post("/purchase-plans", json={
        "sheet_id": sid, "base_revision": 2, "amount_column": "price",
        "lines": [{"row": 1, "account_id": acc},
                  {"row": 1, "account_id": acc}],
    })
    assert duplicate.status_code == 422

    # 60 + 60 > 100: whole plan rejected, no partial reservation.
    over = make_plan(client, sid, 2, [(1, acc), (2, acc)])
    assert over.status_code == 409
    assert client.get(f"/budget-accounts/{acc}").json()["reserved_cents"] == 0

    first = plan_ok(client, sid, 2, [(1, acc)])
    # Account is shared: the second plan cannot consume the same budget.
    second = make_plan(client, sid, 2, [(2, acc)])
    assert second.status_code == 409
    assert client.get(f"/budget-accounts/{acc}").json()["reserved_cents"] == 60
    first_line = line_for(get_plan(client, first["id"]), 1)
    assert first_line["reserved_cents"] == 60
    assert_budget_invariant()


def test_plan_against_existing_sheet_at_current_revision(client):
    sid = sheet(client, blank_rows=2)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 5, 2: 6})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc)])
    assert plan["status"] == "active"
    assert plan["revision"] == 1
    assert plan["base_revision"] == 2


# --------------------------------------------------------------------------
# confirmations
# --------------------------------------------------------------------------
def test_partial_orders_move_reservation_to_committed(client):
    sid = sheet(client, blank_rows=3)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 200, 2: 300})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc)])

    resp = order(client, plan["id"], "req-1", [(1, 120)])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_cents"] == 120
    assert body["items"][0]["account_id"] == acc

    bal = client.get(f"/budget-accounts/{acc}").json()
    assert bal["reserved_cents"] == 500 - 120
    assert bal["committed_cents"] == 120
    assert bal["available_cents"] == 1000 - 500

    # Multiple rows at once, and the second partial order on row 1.
    resp = order(client, plan["id"], "req-2", [(1, 80), (2, 300)])
    assert resp.status_code == 200, resp.text
    plan_state = get_plan(client, plan["id"])
    assert line_for(plan_state, 1)["reserved_cents"] == 0
    assert line_for(plan_state, 1)["ordered_cents"] == 200
    assert line_for(plan_state, 2)["reserved_cents"] == 0
    assert plan_state["reserved_cents"] == 0
    assert plan_state["committed_cents"] == 500
    assert_budget_invariant()

    # Nothing left to order on either row.
    too_much = order(client, plan["id"], "req-3", [(1, 1)])
    assert too_much.status_code == 409


def test_order_validation_and_atomicity(client):
    sid = sheet(client, blank_rows=4)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 100})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc)])

    # Zero / negative amounts are rejected by the schema.
    assert order(client, plan["id"], "z", [(1, 0)]).status_code == 422
    # Amount larger than the line's reservation: nothing written.
    assert order(client, plan["id"], "big", [(1, 101)]).status_code == 409
    # One valid plus one invalid item: whole request rejected.
    bad = order(client, plan["id"], "mixed", [(1, 10), (2, 101)])
    assert bad.status_code == 409
    assert client.get(f"/budget-accounts/{acc}").json()["committed_cents"] == 0
    assert get_plan(client, plan["id"])["reserved_cents"] == 200
    # Row not in the plan / non-existent row.
    assert order(client, plan["id"], "x", [(3, 1)]).status_code == 422
    assert order(client, plan["id"], "y", [(99, 1)]).status_code == 422
    # Duplicate rows in one request are rejected.
    assert order(client, plan["id"], "dup", [(1, 1), (1, 1)]).status_code == 422
    assert get_plan(client, plan["id"])["orders"] == []


def test_confirmation_requires_current_quote_but_tolerates_layout_edits(client):
    sid = sheet(client, blank_rows=4)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 200, 3: 300})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc)])

    # Move rows around and edit an unrelated quote (row 3 is not in the plan).
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "move_rows", "from_row": 2, "to_row": 2, "position": 4},
        {"op": "set_integer", "row": 3, "column": "price", "value": 999},
    ])
    state = get_plan(client, plan["id"])
    # move_rows position is interpreted in the pre-move layout: position 4
    # lands the block after the row that was #4, i.e. at the end.
    assert line_for(state, 1)["current_row"] == 1
    assert line_for(state, 4)["current_row"] == 4
    assert all(line["quote_current"] for line in state["lines"])

    resp = order(client, plan["id"], "ok-after-move", [(1, 50), (4, 60)])
    assert resp.status_code == 200, resp.text

    # Now change a quoted row's amount: confirmation is refused until refresh.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 101},
    ])
    refused = order(client, plan["id"], "stale-quote", [(1, 10), (4, 10)])
    assert refused.status_code == 409
    # The valid item of the refused request must not have been written.
    state = get_plan(client, plan["id"])
    assert line_for(state, 4)["ordered_cents"] == 60


def test_idempotent_replay_and_conflicting_reuse(client):
    sid = sheet(client, blank_rows=3)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 100})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc)])

    first = order(client, plan["id"], "same", [(1, 30), (2, 20)])
    assert first.status_code == 200
    original = first.json()

    # Replaying the same content (items in a different order) returns the
    # identical result without consuming more budget.
    replay = order(client, plan["id"], "same", [(2, 20), (1, 30)])
    assert replay.status_code == 200
    assert replay.json() == original
    bal = client.get(f"/budget-accounts/{acc}").json()
    assert bal["committed_cents"] == 50

    # Same request id with different amounts is rejected.
    clash = order(client, plan["id"], "same", [(1, 31)])
    assert clash.status_code == 409
    assert client.get(f"/budget-accounts/{acc}").json()["committed_cents"] == 50

    # Even after the quote, account and plan all change, the original result
    # is still reproducible by its request id.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 7},
    ])
    order(client, plan["id"], "other", [(2, 10)])
    client.post(f"/purchase-plans/{plan['id']}/cancel", json={})
    replay_after = order(client, plan["id"], "same", [(1, 30), (2, 20)])
    assert replay_after.status_code == 200
    assert replay_after.json() == original


def test_cancelled_plan_rejects_new_orders_but_keeps_committed(client):
    sid = sheet(client, blank_rows=2)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])
    assert order(client, plan["id"], "o1", [(1, 40)]).status_code == 200

    cancelled = client.post(f"/purchase-plans/{plan['id']}/cancel", json={})
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["reserved_cents"] == 0
    # Confirmed spend still occupies the account.
    bal = client.get(f"/budget-accounts/{acc}").json()
    assert bal["committed_cents"] == 40
    assert bal["reserved_cents"] == 0
    assert order(client, plan["id"], "o2", [(1, 10)]).status_code == 409
    again = client.post(f"/purchase-plans/{plan['id']}/cancel", json={})
    assert again.status_code == 409


# --------------------------------------------------------------------------
# refresh / reassign / cancel
# --------------------------------------------------------------------------
def test_refresh_tracks_original_rows_and_releases_deleted_ones(client):
    sid = sheet(client, blank_rows=5)["id"]
    acc = account(client, limit=10_000)["id"]
    other = account(client, code="OTHER", limit=10_000)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 200, 3: 300, 4: 400})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc), (3, acc)])

    # Row 1: update amount; row 2: delete; row 3: move to the end.
    rev = 2
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 150},
        {"op": "delete_rows", "from_row": 2, "to_row": 2},
        {"op": "insert_rows", "position": 2, "count": 1},
        {"op": "set_integer", "row": 2, "column": "price", "value": 777},
        # Old row 3 (now at line 3) moves to the end of the layout.
        {"op": "move_rows", "from_row": 3, "to_row": 3, "position": 5},
    ])
    # Layout now: 1(=old 1), 2(new), 3(old 3? after move), ...
    refreshed = client.post(
        f"/purchase-plans/{plan['id']}/refresh", json={}
    )
    assert refreshed.status_code == 200, refreshed.text
    state = refreshed.json()
    by_row_id = {line["row_id"]: line for line in state["lines"]}

    old_row_ids = [line["row_id"] for line in plan["lines"]]
    # The deleted line is kept as an orphan (so its history stays queryable)
    # but no longer holds a reservation, and the row inserted at its old
    # position is a new identity that never joins the plan.
    assert set(by_row_id) == set(old_row_ids)
    assert by_row_id[old_row_ids[0]]["quoted_total_cents"] == 150
    assert by_row_id[old_row_ids[0]]["reserved_cents"] == 150
    gone = by_row_id[old_row_ids[1]]
    assert gone["orphaned"] is True
    assert gone["row_exists"] is False
    assert gone["reserved_cents"] == 0
    # The inserted row's 777 is not part of the plan.
    assert all(line["quoted_total_cents"] != 777 for line in state["lines"])
    # Moving the row did not change its identity or reservation.
    assert by_row_id[old_row_ids[2]]["reserved_cents"] == 300
    assert by_row_id[old_row_ids[2]]["current_row"] == 5
    assert state["reserved_cents"] == 450
    bal = client.get(f"/budget-accounts/{acc}").json()
    assert bal["reserved_cents"] == 450

    # Reassign the surviving lines to another account, then refresh again.
    rows = {line["row_id"]: line["current_row"] for line in state["lines"]}
    moved = client.post(f"/purchase-plans/{plan['id']}/reassign", json={
        "lines": [{"row": rows[old_row_ids[0]], "account_id": other}],
    })
    assert moved.status_code == 200, moved.text
    assert client.get(f"/budget-accounts/{acc}").json()["reserved_cents"] == 300
    assert client.get(f"/budget-accounts/{other}").json()["reserved_cents"] == 150


def test_refresh_keeps_past_orders_and_account_attribution(client):
    sid = sheet(client, blank_rows=2)["id"]
    acc_a = account(client, "A", 1000)["id"]
    acc_b = account(client, "B", 1000)["id"]
    set_ints(client, sid, 1, {1: 100})
    plan = plan_ok(client, sid, 2, [(1, acc_a)])
    assert order(client, plan["id"], "o1", [(1, 40)]).status_code == 200

    # Reassign is allowed while the plan lives.
    resp = client.post(f"/purchase-plans/{plan['id']}/reassign", json={
        "lines": [{"row": 1, "account_id": acc_b}],
    })
    assert resp.status_code == 200
    # Only the remaining reservation moves; past spend stays on account A.
    assert client.get(f"/budget-accounts/{acc_a}").json()["committed_cents"] == 40
    assert client.get(f"/budget-accounts/{acc_a}").json()["reserved_cents"] == 0
    assert client.get(f"/budget-accounts/{acc_b}").json()["reserved_cents"] == 60

    # Quote rises: only the difference (new total - already ordered) is
    # reserved; the already ordered part is not reserved twice.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 130},
    ])
    state = client.post(
        f"/purchase-plans/{plan['id']}/refresh", json={}
    ).json()
    line = line_for(state, 1)
    assert line["quoted_total_cents"] == 130
    assert line["ordered_cents"] == 40
    assert line["reserved_cents"] == 90
    # Second order uses the refreshed quote baseline.
    assert order(client, plan["id"], "o2", [(1, 90)]).status_code == 200

    # Quote falls below what was already ordered: no reservation, orders keep
    # their original account; a further confirmation is impossible.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 50},
    ])
    state = client.post(
        f"/purchase-plans/{plan['id']}/refresh", json={}
    ).json()
    line = line_for(state, 1)
    assert line["ordered_cents"] == 130
    assert line["reserved_cents"] == 0
    assert order(client, plan["id"], "o3", [(1, 1)]).status_code == 409
    assert_budget_invariant()


def test_refresh_failure_is_atomic_and_can_reuse_freed_budget(client):
    sid = sheet(client, blank_rows=3)["id"]
    acc = account(client, limit=300)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 100, 3: 100})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc), (3, acc)])

    # Rows 1..3 grow to 150 each while row 2 is deleted: 300 limit.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 150},
        {"op": "set_integer", "row": 3, "column": "price", "value": 150},
        {"op": "delete_rows", "from_row": 2, "to_row": 2},
    ])
    resp = client.post(f"/purchase-plans/{plan['id']}/refresh", json={})
    # The freed 100 from the deleted row is reused, but 150+150 > 300? It is
    # exactly 300, so this refresh succeeds.
    assert resp.status_code == 200, resp.text
    state = resp.json()
    assert state["reserved_cents"] == 300

    # Make it fail: raise one row beyond the limit. State must be unchanged.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 151},
    ])
    before = get_plan(client, plan["id"])
    failed = client.post(f"/purchase-plans/{plan['id']}/refresh", json={})
    assert failed.status_code == 409
    after = get_plan(client, plan["id"])
    assert after == before

    # Invalid amount on a surviving row also fails the whole refresh.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 0},
    ])
    before = get_plan(client, plan["id"])
    invalid = client.post(f"/purchase-plans/{plan['id']}/refresh", json={})
    assert invalid.status_code == 422
    assert get_plan(client, plan["id"]) == before
    assert_budget_invariant()


def test_refresh_reuses_released_budget_within_one_operation(client):
    sid = sheet(client, blank_rows=3)["id"]
    acc = account(client, limit=200)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 100})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc)])

    # Row 1 shrinks to 10 (frees 90), row 2 grows to 190 (+90). Individually
    # neither could be applied against the old balances, together they fit.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 10},
        {"op": "set_integer", "row": 2, "column": "price", "value": 190},
    ])
    resp = client.post(f"/purchase-plans/{plan['id']}/refresh", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["reserved_cents"] == 200

    # Reverse order (growth applied first conceptually) still works because
    # the check is against post-change balances.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 100},
        {"op": "set_integer", "row": 2, "column": "price", "value": 100},
    ])
    resp = client.post(f"/purchase-plans/{plan['id']}/refresh", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["reserved_cents"] == 200


def test_cancel_releases_all_remaining_reservation(client):
    sid = sheet(client, blank_rows=3)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 200})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc)])
    assert order(client, plan["id"], "o1", [(1, 10)]).status_code == 200

    resp = client.post(f"/purchase-plans/{plan['id']}/cancel", json={})
    assert resp.status_code == 200
    bal = client.get(f"/budget-accounts/{acc}").json()
    assert bal["reserved_cents"] == 0
    assert bal["committed_cents"] == 10
    assert bal["available_cents"] == 990
    assert_budget_invariant()
    # Freed budget can fund a brand new plan immediately.
    plan_ok(client, sid, 2, [(2, acc)])
    refreshed = client.post(f"/purchase-plans/{plan['id']}/refresh", json={})
    assert refreshed.status_code == 409


# --------------------------------------------------------------------------
# query surface
# --------------------------------------------------------------------------
def test_plan_read_model_exposes_quotes_reservations_and_orders(client):
    sid = sheet(client, blank_rows=2)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])
    order(client, plan["id"], "o1", [(1, 25)])

    state = get_plan(client, plan["id"])
    line = state["lines"][0]
    assert line["quoted_total_cents"] == 100
    assert line["current_total_cents"] == 100
    assert line["reserved_cents"] == 75
    assert line["ordered_cents"] == 25
    assert line["quote_revision"] == 2
    assert state["accounts"][0]["limit_cents"] == 1000
    assert state["accounts"][0]["reserved_cents"] == 75
    assert state["accounts"][0]["committed_cents"] == 25
    assert state["accounts"][0]["available_cents"] == 900

    orders = client.get(f"/purchase-plans/{plan['id']}/orders").json()
    assert len(orders["orders"]) == 1
    assert orders["orders"][0]["request_id"] == "o1"
    assert orders["orders"][0]["items"][0]["amount_cents"] == 25

    audit = client.get(f"/purchase-plans/{plan['id']}/audit").json()
    assert [e["event_type"] for e in audit["events"]] == [
        "plan_created", "orders_confirmed",
    ]

    listed = client.get("/purchase-plans", params={"sheet_id": sid}).json()
    assert [p["id"] for p in listed["plans"]] == [plan["id"]]
    assert client.get("/purchase-plans/999").status_code == 404


# --------------------------------------------------------------------------
# concurrency and durability
# --------------------------------------------------------------------------
def test_concurrent_plans_never_exceed_shared_budget(client):
    sid = sheet(client, blank_rows=10)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {r: 100 for r in range(1, 11)})

    barrier = threading.Barrier(10)
    results: list[int] = []
    lock = threading.Lock()

    def worker(row: int) -> None:
        barrier.wait()
        resp = make_plan(client, sid, 2, [(row, acc)])
        with lock:
            results.append(resp.status_code)

    threads = [threading.Thread(target=worker, args=(r,)) for r in range(1, 11)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(201) == 10  # all ten fit exactly, the limit is 1000
    bal = client.get(f"/budget-accounts/{acc}").json()
    assert bal["reserved_cents"] == 1000
    # There is no row 11, but even reusing a row in a new plan would fail the
    # budget check (a duplicate line within one plan is rejected earlier).
    over = make_plan(client, sid, 2, [(1, acc)])
    assert over.status_code == 409
    assert client.get(f"/budget-accounts/{acc}").json()["reserved_cents"] == 1000
    assert_budget_invariant()


def test_concurrent_orders_on_one_line_respect_reservation(client):
    sid = sheet(client, blank_rows=1)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])

    barrier = threading.Barrier(6)
    results: list[int] = []
    lock = threading.Lock()

    def worker(n: int) -> None:
        barrier.wait()
        resp = order(client, plan["id"], f"req-{n}", [(1, 30)])
        with lock:
            results.append(resp.status_code)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 100 cents can fund at most three orders of 30.
    assert results.count(200) == 3
    assert results.count(409) == 3
    bal = client.get(f"/budget-accounts/{acc}").json()
    assert bal["committed_cents"] == 90
    assert bal["reserved_cents"] == 10
    assert_budget_invariant()


def test_concurrent_quote_edit_and_order_are_serialisable(client):
    """An order racing a quote edit sees either the old or the new quote."""
    sid = sheet(client, blank_rows=3)["id"]
    acc = account(client, limit=100_000)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 100, 3: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])

    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def editor() -> None:
        barrier.wait()
        rev = client.get(f"/sheets/{sid}").json()["revision"]
        outcomes["edit"] = batch(client, sid, rev, [
            {"op": "set_integer", "row": 1, "column": "price", "value": 999},
        ])

    def buyer() -> None:
        barrier.wait()
        outcomes["order"] = order(client, plan["id"], "race", [(1, 10)])

    threads = [threading.Thread(target=editor), threading.Thread(target=buyer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    resp = outcomes["order"]
    state = get_plan(client, plan["id"])
    if resp.status_code == 200:
        # Order committed before the edit: it was quoted at 100.
        assert state["committed_cents"] == 10
        assert line_for(state, 1)["quoted_total_cents"] == 100
    else:
        # Order ran after the edit and correctly refused the stale quote.
        assert resp.status_code == 409
        assert state["committed_cents"] == 0
    # The edit itself always commits, and the order either preceded it or
    # was refused against the new quote - a serialisable outcome.
    assert isinstance(outcomes["edit"], dict)
    assert outcomes["edit"]["revision"] == 3


def test_state_survives_restart(client, tmp_path):
    sid = sheet(client, blank_rows=2)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 300})
    plan = plan_ok(client, sid, 2, [(1, acc)])
    first = order(client, plan["id"], "o1", [(1, 100)]).json()
    before = get_plan(client, plan["id"])

    # Simulate a process restart: reload the modules and build a new client
    # on the same database file.
    import importlib

    from fastapi.testclient import TestClient

    from app import db as db_module
    from app import main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)
    db_module.init_db(config.DB_PATH)
    with TestClient(main_module.app) as restarted:
        after = restarted.get(f"/purchase-plans/{plan['id']}").json()
        assert after == before
        # Idempotent replay of the pre-restart request still works.
        replay = restarted.post(
            f"/purchase-plans/{plan['id']}/orders",
            json={"request_id": "o1", "items": [
                {"row": 1, "amount_cents": 100},
            ]},
        )
        assert replay.status_code == 200
        assert replay.json() == first
        # New work continues from the durable state.
        assert restarted.post(
            f"/purchase-plans/{plan['id']}/orders",
            json={"request_id": "o2", "items": [
                {"row": 1, "amount_cents": 200},
            ]},
        ).status_code == 200
        bal = restarted.get(f"/budget-accounts/{acc}").json()
        assert bal["committed_cents"] == 300
        assert bal["reserved_cents"] == 0


# --------------------------------------------------------------------------
# addressing, revisions and edge cases
# --------------------------------------------------------------------------
def test_lines_can_be_addressed_by_permanent_row_id(client):
    sid = sheet(client, blank_rows=4)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 200})
    plan = plan_ok(client, sid, 2, [(1, acc), (2, acc)])
    row_one_id = line_for(plan, 1)["row_id"]

    # Move the first line's row to the bottom; target it by row_id.
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "move_rows", "from_row": 1, "to_row": 1, "position": 4},
    ])
    resp = client.post(f"/purchase-plans/{plan['id']}/orders", json={
        "request_id": "by-id",
        "items": [{"row_id": row_one_id, "amount_cents": 25}],
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["row_id"] == row_one_id

    # Both row and row_id, or neither, are rejected.
    bad = client.post(f"/purchase-plans/{plan['id']}/orders", json={
        "request_id": "both",
        "items": [{"row": 1, "row_id": row_one_id, "amount_cents": 1}],
    })
    assert bad.status_code == 422
    bad = client.post(f"/purchase-plans/{plan['id']}/orders", json={
        "request_id": "neither",
        "items": [{"amount_cents": 1}],
    })
    assert bad.status_code == 422
    # An unknown row_id is a clean 422, nothing written.
    bad = client.post(f"/purchase-plans/{plan['id']}/orders", json={
        "request_id": "ghost", "items": [{"row_id": 9999, "amount_cents": 1}],
    })
    assert bad.status_code == 422


def test_plan_revision_token_rejects_stale_writes(client):
    sid = sheet(client, blank_rows=2)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])
    assert plan["revision"] == 1

    stale = order(client, plan["id"], "s1", [(1, 10)], revision=99)
    assert stale.status_code == 409
    ok = order(client, plan["id"], "s2", [(1, 10)], revision=1)
    assert ok.status_code == 200
    # Revision advanced by the confirmation.
    assert get_plan(client, plan["id"])["revision"] == 2
    stale_cancel = client.post(
        f"/purchase-plans/{plan['id']}/cancel", json={"revision": 1}
    )
    assert stale_cancel.status_code == 409
    stale_refresh = client.post(
        f"/purchase-plans/{plan['id']}/refresh", json={"revision": 1}
    )
    assert stale_refresh.status_code == 409


def test_sheet_edit_and_plan_share_one_write_order(client):
    """A sheet edit bumps the plan revision in the same transaction."""
    sid = sheet(client, blank_rows=2)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 2, "column": "price", "value": 5},
    ])
    # The quote of row 1 did not change, so ordering is still allowed, but
    # the plan revision advanced with the sheet edit.
    assert get_plan(client, plan["id"])["revision"] == plan["revision"] + 1
    assert order(client, plan["id"], "o", [(1, 10)]).status_code == 200


def test_refresh_of_plan_after_cancel_and_unknown_ids(client):
    sid = sheet(client, blank_rows=1)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])
    client.post(f"/purchase-plans/{plan['id']}/cancel", json={})
    assert client.post(
        f"/purchase-plans/{plan['id']}/refresh", json={}
    ).status_code == 409
    assert client.post(
        f"/purchase-plans/{plan['id']}/reassign",
        json={"lines": [{"row": 1, "account_id": acc}]},
    ).status_code == 409
    assert client.post(
        "/purchase-plans/999/orders",
        json={"request_id": "x", "items": [{"row": 1, "amount_cents": 1}]},
    ).status_code == 404
    assert client.post(
        "/purchase-plans/999/cancel", json={}
    ).status_code == 404
    assert client.post(
        "/purchase-plans",
        json={"sheet_id": sid, "base_revision": 2,
              "amount_column": "price",
              "lines": [{"row": 1, "account_id": 999}]},
    ).status_code == 404


def test_refresh_with_explicit_stale_base_revision_is_rejected(client):
    sid = sheet(client, blank_rows=2)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])
    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [
        {"op": "set_integer", "row": 1, "column": "price", "value": 120},
    ])
    before = get_plan(client, plan["id"])
    stale = client.post(
        f"/purchase-plans/{plan['id']}/refresh",
        json={"base_revision": 2},
    )
    assert stale.status_code == 409
    assert get_plan(client, plan["id"]) == before
    fresh = client.post(
        f"/purchase-plans/{plan['id']}/refresh",
        json={"base_revision": 3},
    )
    assert fresh.status_code == 200
    assert fresh.json()["reserved_cents"] == 120


def test_out_of_plan_rows_and_deleted_rows_cannot_be_ordered(client):
    sid = sheet(client, blank_rows=4)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])

    rev = client.get(f"/sheets/{sid}").json()["revision"]
    batch(client, sid, rev, [{"op": "delete_rows", "from_row": 1, "to_row": 1}])
    # Deleted row identity is rejected even though a row still sits at line 1.
    assert order(client, plan["id"], "deleted", [(1, 10)]).status_code == 422
    # Before refreshing there is nothing quotable; the orphan line is refused
    # by row_id too.
    row_id = plan["lines"][0]["row_id"]
    assert client.post(f"/purchase-plans/{plan['id']}/orders", json={
        "request_id": "deleted-id",
        "items": [{"row_id": row_id, "amount_cents": 10}],
    }).status_code == 409
    assert get_plan(client, plan["id"])["committed_cents"] == 0


def test_two_plans_reserve_separately_and_replay_is_plan_scoped(client):
    sid = sheet(client, blank_rows=2)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100, 2: 200})
    p1 = plan_ok(client, sid, 2, [(1, acc)])
    p2 = plan_ok(client, sid, 2, [(2, acc)])
    assert client.get(f"/budget-accounts/{acc}").json()["reserved_cents"] == 300

    # Identical request ids in different plans are independent.
    a = order(client, p1["id"], "shared-id", [(1, 10)])
    b = order(client, p2["id"], "shared-id", [(2, 10)])
    assert a.status_code == b.status_code == 200
    assert a.json()["id"] != b.json()["id"]
    assert a.json()["plan_id"] == p1["id"]

    # Both plans are visible in the list with their own totals.
    listed = client.get("/purchase-plans").json()["plans"]
    assert {p["id"] for p in listed} == {p1["id"], p2["id"]}
    assert sum(p["reserved_cents"] for p in listed) == 280
    assert sum(p["committed_cents"] for p in listed) == 20
    assert_budget_invariant()


def test_concurrent_refresh_and_order_remain_consistent(client):
    sid = sheet(client, blank_rows=1)["id"]
    acc = account(client, limit=1000)["id"]
    set_ints(client, sid, 1, {1: 100})
    plan = plan_ok(client, sid, 2, [(1, acc)])

    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def refresher() -> None:
        barrier.wait()
        results["refresh"] = client.post(
            f"/purchase-plans/{plan['id']}/refresh", json={}
        )

    def buyer() -> None:
        barrier.wait()
        results["order"] = order(client, plan["id"], "r", [(1, 40)])

    threads = [threading.Thread(target=refresher), threading.Thread(target=buyer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results["refresh"].status_code == 200
    assert results["order"].status_code == 200
    # Both were applied exactly once in some serial order.
    state = get_plan(client, plan["id"])
    assert state["committed_cents"] == 40
    assert state["reserved_cents"] == 60
    bal = client.get(f"/budget-accounts/{acc}").json()
    assert bal["committed_cents"] == 40
    assert bal["reserved_cents"] == 60
    assert_budget_invariant()
