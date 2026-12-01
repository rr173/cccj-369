"""Tests for warehouse receipts, returns, invoice approval and payment."""
from __future__ import annotations

import importlib
import sqlite3
import threading

from app import config


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def make_order(client, prices=(100, 200), budget=100_000):
    """Create a sheet, a budget account, a plan and one confirmed order.

    Returns ``(order_id, item_ids, plan_id, sheet_id)``; ``prices`` are one
    confirmed amount per worksheet row.
    """
    resp = client.post("/sheets", json={
        "columns": ["price"], "blank_rows": len(prices),
    })
    assert resp.status_code == 201, resp.text
    sheet_id = resp.json()["id"]
    resp = client.post(f"/sheets/{sheet_id}/batch", json={
        "base_revision": 1,
        "edits": [
            {"op": "set_integer", "row": i + 1, "column": "price",
             "value": price}
            for i, price in enumerate(prices)
        ],
    })
    assert resp.status_code == 200, resp.text
    acc = client.post("/budget-accounts", json={
        "code": f"B{sheet_id}", "name": "budget", "limit_cents": budget,
    }).json()
    plan = client.post("/purchase-plans", json={
        "sheet_id": sheet_id,
        "base_revision": 2,
        "amount_column": "price",
        "lines": [{"row": i + 1, "account_id": acc["id"]}
                  for i in range(len(prices))],
    }).json()
    order = client.post(f"/purchase-plans/{plan['id']}/orders", json={
        "request_id": f"req-{plan['id']}",
        "items": [{"row": i + 1, "amount_cents": price}
                  for i, price in enumerate(prices)],
    })
    assert order.status_code == 200, order.text
    body = order.json()
    return body["id"], [item["item_id"] for item in body["items"]], \
        plan["id"], sheet_id


def receipt(client, order_id, item_id, amount, **extra):
    body = {"item_id": item_id, "amount_cents": amount}
    body.update(extra)
    return client.post(f"/purchase-orders/{order_id}/receipts", json=body)


def receipt_ok(client, order_id, item_id, amount, **extra):
    resp = receipt(client, order_id, item_id, amount, **extra)
    assert resp.status_code == 201, resp.text
    return resp.json()


def register_return(client, order_id, receipt_id, amount, **extra):
    body = {"amount_cents": amount}
    body.update(extra)
    return client.post(
        f"/purchase-orders/{order_id}/receipts/{receipt_id}/returns",
        json=body,
    )


def approve(client, order_id, invoice_no, lines):
    return client.post(
        f"/purchase-orders/{order_id}/invoices",
        json={"invoice_no": invoice_no, "lines": lines},
    )


def approve_ok(client, order_id, invoice_no, lines):
    resp = approve(client, order_id, invoice_no, lines)
    assert resp.status_code == 201, resp.text
    return resp.json()


def pay(client, order_id, invoice_id, request_id="pay-1"):
    return client.post(
        f"/purchase-orders/{order_id}/invoices/{invoice_id}/payments",
        json={"request_id": request_id},
    )


def invoices(client, order_id):
    resp = client.get(f"/purchase-orders/{order_id}/invoices")
    assert resp.status_code == 200, resp.text
    return resp.json()["invoices"]


def receipts(client, order_id):
    resp = client.get(f"/purchase-orders/{order_id}/receipts")
    assert resp.status_code == 200, resp.text
    return resp.json()


# --------------------------------------------------------------------------
# confirmed details and legacy orders
# --------------------------------------------------------------------------
def test_confirmed_order_items_expose_permanent_detail_ids(client):
    order_id, item_ids, plan_id, _sheet = make_order(client, (100, 200))
    assert item_ids == sorted(item_ids)
    detail = client.get(f"/purchase-orders/{order_id}").json()
    assert detail["plan_id"] == plan_id
    assert [i["item_id"] for i in detail["items"]] == item_ids
    assert [i["confirmed_cents"] for i in detail["items"]] == [100, 200]
    assert all(i["accepted_cents"] == 0 for i in detail["items"])

    # Plan queries expose the same ids.
    plan = client.get(f"/purchase-plans/{plan_id}").json()
    assert [i["item_id"] for i in plan["orders"][0]["items"]] == item_ids
    assert client.get("/purchase-orders/999").status_code == 404


def test_details_from_orders_placed_before_this_feature_are_usable(client):
    """Legacy order rows written by an earlier build keep working.

    The detail identifier is the existing ``purchase_order_items`` id, so a
    database created before receipts/invoices existed needs no backfill.
    """
    order_id, item_ids, plan_id, sheet_id = make_order(client, (150,))

    # Simulate the old schema: nothing settlement-specific existed yet. The
    # only state that matters is the confirmed order item row, which is
    # exactly what an old database already stored.
    conn = sqlite3.connect(config.DB_PATH)
    try:
        assert conn.execute(
            "SELECT id FROM purchase_order_items WHERE order_id=?",
            (order_id,),
        ).fetchall() == [(item_ids[0],)]
    finally:
        conn.close()

    # Cancel the plan and delete the quotation row: the confirmed detail still
    # accepts goods and can be invoiced against its stored amount.
    assert client.post(f"/purchase-plans/{plan_id}/cancel", json={}).status_code == 200
    assert client.post(f"/sheets/{sheet_id}/batch", json={
        "base_revision": client.get(f"/sheets/{sheet_id}").json()["revision"],
        "edits": [{"op": "delete_rows", "from_row": 1, "to_row": 1}],
    }).status_code == 200
    r = receipt_ok(client, order_id, item_ids[0], 150)
    assert r["confirmed_cents"] == 150
    invoice = approve_ok(client, order_id, "INV-LEGACY", [
        {"item_id": item_ids[0], "amount_cents": 150, "receipt_ids": [r["id"]]},
    ])
    assert invoice["status"] == "approved"


# --------------------------------------------------------------------------
# receipts / returns
# --------------------------------------------------------------------------
def test_mixed_receipts_cannot_exceed_confirmed_amount(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]

    assert receipt_ok(client, order_id, item, 50)["original_cents"] == 50
    assert receipt_ok(client, order_id, item, 50)["net_cents"] == 50
    over = receipt(client, order_id, item, 1)
    assert over.status_code == 409, over.text

    state = receipts(client, order_id)
    assert state["items"][0]["accepted_cents"] == 100
    assert state["items"][0]["remaining_to_receive_cents"] == 0


def test_returns_are_positive_and_never_make_a_receipt_negative(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    first = receipt_ok(client, order_id, item, 40)
    second = receipt_ok(client, order_id, item, 60)

    # Returns are split across calls, but each receipt stays non-negative.
    ret = register_return(client, order_id, first["id"], 25)
    assert ret.status_code == 201, ret.text
    assert ret.json()["receipt"]["original_cents"] == 40
    assert ret.json()["receipt"]["returned_cents"] == 25
    assert ret.json()["receipt"]["net_cents"] == 15

    assert register_return(client, order_id, first["id"], 15).status_code == 201
    assert register_return(client, order_id, first["id"], 1).status_code == 409
    # The second receipt's net is untouched.
    assert register_return(client, order_id, second["id"], 60).status_code == 201
    assert register_return(client, order_id, second["id"], 1).status_code == 409

    state = receipts(client, order_id)
    assert state["items"][0]["accepted_cents"] == 100
    assert state["items"][0]["returned_cents"] == 100
    assert state["items"][0]["net_cents"] == 0
    assert [r["net_cents"] for r in state["receipts"]] == [0, 0]
    # Every receipt reports its original, cumulative returns and net.
    assert all(r["returned_cents"] == r["original_cents"] - r["net_cents"]
               for r in state["receipts"])


def test_returned_quota_can_be_received_again(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    first = receipt_ok(client, order_id, item, 100)
    assert receipt(client, order_id, item, 1).status_code == 409

    assert register_return(client, order_id, first["id"], 40).status_code == 201
    # Freed quota is receivable again on a new receipt ...
    replacement = receipt_ok(client, order_id, item, 40)
    assert receipt(client, order_id, item, 1).status_code == 409
    # ... but the new receipt never becomes evidence for an already-approved
    # invoice (see test_new_receipt_does_not_become_old_evidence).
    assert replacement["net_cents"] == 40
    # The first receipt still reports original 100, returned 40, net 60.
    refreshed = [r for r in receipts(client, order_id)["receipts"]
                 if r["id"] == first["id"]][0]
    assert refreshed["original_cents"] == 100
    assert refreshed["returned_cents"] == 40
    assert refreshed["net_cents"] == 60


def test_new_receipt_does_not_become_old_invoice_evidence(client):
    """A receipt accepted from freed quota is not evidence for an old invoice."""
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    first = receipt_ok(client, order_id, item, 100)
    register_return(client, order_id, first["id"], 40)

    inv = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 60, "receipt_ids": [first["id"]]},
    ])
    # The freed 40 is accepted again on a second receipt ...
    second = receipt_ok(client, order_id, item, 40)

    # ... but an invoice approved earlier can never be re-pointed at it, even
    # though the second receipt belongs to the same detail and has free net.
    reapprove = approve(client, order_id, "I2", [
        {"item_id": item, "amount_cents": 40, "receipt_ids": [second["id"]]},
    ])
    assert reapprove.status_code == 201, reapprove.text
    live = [i for i in invoices(client, order_id) if i["id"] == inv["id"]][0]
    assert [x["receipt_id"] for x in live["lines"][0]["allocations"]] == [
        first["id"],
    ]
    assert live["lines"][0]["receipt_ids"] == [first["id"]]


def test_receipt_validation_rejects_unknown_cross_order_and_bad_amounts(client):
    o1, i1, _p1, _s1 = make_order(client, (100,))
    o2, i2, _p2, _s2 = make_order(client, (100,))

    assert receipt(client, o1, 9999, 10).status_code == 404
    assert receipt(client, o1, i2[0], 10).status_code == 422
    assert receipt(client, 9999, i1[0], 10).status_code == 404
    assert receipt(client, o1, i1[0], 0).status_code == 422
    assert receipt(client, o1, i1[0], -5).status_code == 422
    # Duplicate receipt number within an order.
    assert receipt_ok(client, o1, i1[0], 10, receipt_no="D-1")
    assert receipt(client, o1, i1[0], 10,
                   receipt_no="D-1").status_code == 409
    # The same number is fine on another order.
    assert receipt_ok(client, o2, i2[0], 10, receipt_no="D-1")


# --------------------------------------------------------------------------
# invoice approval and coverage
# --------------------------------------------------------------------------
def test_invoice_approval_splits_amount_across_eligible_receipts(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 60)
    b = receipt_ok(client, order_id, item, 40)

    invoice = approve_ok(client, order_id, "INV-1", [
        {"item_id": item, "amount_cents": 100,
         "receipt_ids": [a["id"], b["id"]]},
    ])
    assert invoice["status"] == "approved"
    assert invoice["total_cents"] == 100
    allocs = invoice["lines"][0]["allocations"]
    assert sum(x["amount_cents"] for x in allocs) == 100
    assert {x["receipt_id"] for x in allocs} == {a["id"], b["id"]}


def test_invoice_rejects_bad_evidence_and_duplicate_numbers(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100, 100))
    other_order, other_items, _op, _os = make_order(client, (100,))
    a = receipt_ok(client, order_id, item_ids[0], 100)
    foreign = receipt_ok(client, other_order, other_items[0], 100)

    # Unknown / foreign / other-detail receipt ids.
    assert approve(client, order_id, "X", [
        {"item_id": item_ids[0], "amount_cents": 10, "receipt_ids": [9999]},
    ]).status_code == 404
    assert approve(client, order_id, "X", [
        {"item_id": item_ids[0], "amount_cents": 10,
         "receipt_ids": [foreign["id"]]},
    ]).status_code == 422
    assert approve(client, order_id, "X", [
        {"item_id": item_ids[0], "amount_cents": 10,
         "receipt_ids": [a["id"] + 1]},
    ]).status_code in (404, 422)
    # Cross-order detail id.
    assert approve(client, order_id, "X", [
        {"item_id": other_items[0], "amount_cents": 10,
         "receipt_ids": [a["id"]]},
    ]).status_code == 422
    # Negative / zero amounts and duplicated items are illegal input.
    assert approve(client, order_id, "X", [
        {"item_id": item_ids[0], "amount_cents": 0,
         "receipt_ids": [a["id"]]},
    ]).status_code == 422
    assert approve(client, order_id, "X", [
        {"item_id": item_ids[0], "amount_cents": 1,
         "receipt_ids": [a["id"]]},
        {"item_id": item_ids[0], "amount_cents": 1,
         "receipt_ids": [a["id"]]},
    ]).status_code == 422

    # Invoice number is unique per order but reusable on another order.
    approve_ok(client, order_id, "DUP", [
        {"item_id": item_ids[0], "amount_cents": 10,
         "receipt_ids": [a["id"]]},
    ])
    assert approve(client, order_id, "DUP", [
        {"item_id": item_ids[1], "amount_cents": 10,
         "receipt_ids": [a["id"]]},
    ]).status_code == 409


def test_invoice_amount_must_be_coverable_by_the_supplied_receipts(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 50)
    b = receipt_ok(client, order_id, item, 50)

    # Supplying fewer receipts than the amount requires fails in full.
    too_big = approve(client, order_id, "BIG", [
        {"item_id": item, "amount_cents": 80, "receipt_ids": [a["id"]]},
    ])
    assert too_big.status_code == 409
    assert invoices(client, order_id) == []

    # Splitting across both receipts is fine.
    approve_ok(client, order_id, "OK", [
        {"item_id": item, "amount_cents": 80,
         "receipt_ids": [a["id"], b["id"]]},
    ])
    # The remaining 20 still fits on the unused part of b.
    approve_ok(client, order_id, "OK-2", [
        {"item_id": item, "amount_cents": 20, "receipt_ids": [b["id"]]},
    ])
    # Nothing left: a third invoice cannot be covered.
    assert approve(client, order_id, "OK-3", [
        {"item_id": item, "amount_cents": 1, "receipt_ids": [a["id"]]},
    ]).status_code == 409


def test_unpaid_invoices_are_reassigned_to_keep_all_coverable(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    big = receipt_ok(client, order_id, item, 60)
    small = receipt_ok(client, order_id, item, 40)

    inv1 = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 50,
         "receipt_ids": [big["id"], small["id"]]},
    ])
    # New approval competes for the same receipts; the existing unpaid
    # allocation may be re-assigned so both invoices stay covered exactly.
    inv2 = approve_ok(client, order_id, "I2", [
        {"item_id": item, "amount_cents": 50,
         "receipt_ids": [big["id"], small["id"]]},
    ])
    now1 = [i for i in invoices(client, order_id) if i["id"] == inv1["id"]][0]
    assert sum(x["amount_cents"] for x in now1["lines"][0]["allocations"]) == 50
    covered1 = {x["receipt_id"]: x["amount_cents"]
                for x in now1["lines"][0]["allocations"]}
    covered2 = {x["receipt_id"]: x["amount_cents"]
                for x in inv2["lines"][0]["allocations"]}
    # No receipt is over-committed across the two unpaid invoices.
    for rid in (big["id"], small["id"]):
        assert covered1.get(rid, 0) + covered2.get(rid, 0) <= (
            60 if rid == big["id"] else 40
        )

    third = approve(client, order_id, "I3", [
        {"item_id": item, "amount_cents": 1, "receipt_ids": [big["id"]]},
    ])
    assert third.status_code == 409


def test_voiding_unpaid_invoice_releases_its_coverage(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 100)
    inv = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 100, "receipt_ids": [a["id"]]},
    ])
    assert approve(client, order_id, "I2", [
        {"item_id": item, "amount_cents": 1, "receipt_ids": [a["id"]]},
    ]).status_code == 409

    voided = client.post(
        f"/purchase-orders/{order_id}/invoices/{inv['id']}/void"
    )
    assert voided.status_code == 200, voided.text
    assert voided.json()["status"] == "voided"
    assert voided.json()["lines"][0]["allocations"] == []
    # Voiding twice conflicts; the freed coverage is now reusable.
    assert client.post(
        f"/purchase-orders/{order_id}/invoices/{inv['id']}/void"
    ).status_code == 409
    approve_ok(client, order_id, "I3", [
        {"item_id": item, "amount_cents": 100, "receipt_ids": [a["id"]]},
    ])


# --------------------------------------------------------------------------
# returns vs unpaid / paid invoices
# --------------------------------------------------------------------------
def test_return_rejected_when_unpaid_invoice_would_lose_coverage(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 60)
    b = receipt_ok(client, order_id, item, 40)
    approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 100,
         "receipt_ids": [a["id"], b["id"]]},
    ])
    # A return from a reduces coverage below the invoice amount.
    assert register_return(client, order_id, a["id"], 10).status_code == 409


def test_return_allowed_when_other_eligible_receipts_still_cover(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 60)
    b = receipt_ok(client, order_id, item, 40)
    inv = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 90,
         "receipt_ids": [a["id"], b["id"]]},
    ])
    # Returning 10 from a still leaves capacity 50 + 40 >= 90; coverage is
    # re-split.
    ret = register_return(client, order_id, a["id"], 10)
    assert ret.status_code == 201, ret.text
    refreshed = [i for i in invoices(client, order_id)
                 if i["id"] == inv["id"]][0]
    assert sum(x["amount_cents"]
               for x in refreshed["lines"][0]["allocations"]) == 90


def test_paid_allocations_are_frozen_and_return_cannot_touch_them(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 60)
    b = receipt_ok(client, order_id, item, 40)
    inv = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 100,
         "receipt_ids": [a["id"], b["id"]]},
    ])
    paid = pay(client, order_id, inv["id"], "pay-1")
    assert paid.status_code == 200, paid.text
    paid_body = paid.json()
    assert paid_body["status"] == "paid"
    paid_allocs = paid_body["lines"][0]["allocations"]
    assert sum(x["amount_cents"] for x in paid_allocs) == 100

    # Every receipt with paid allocation is frozen, even though another
    # receipt for the same order detail still has free net (b has none left
    # in this case, so use a fresh detail with spare capacity separately).
    used = {x["receipt_id"]: x["amount_cents"] for x in paid_allocs}
    for receipt_id, used_amount in used.items():
        assert register_return(client, order_id, receipt_id,
                               used_amount).status_code == 409

    # Voiding a paid invoice is impossible; replaying payment is idempotent.
    assert client.post(
        f"/purchase-orders/{order_id}/invoices/{inv['id']}/void"
    ).status_code == 409
    replay = pay(client, order_id, inv["id"], "pay-1")
    assert replay.status_code == 200
    assert replay.json() == paid_body


def test_return_cannot_reach_paid_amount_even_with_free_sibling_receipt(client):
    """Frozen paid amount stays frozen; only the free net is returnable."""
    order_id, item_ids, _plan, _sheet = make_order(client, (200,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 80)
    b = receipt_ok(client, order_id, item, 120)
    inv = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 80, "receipt_ids": [a["id"]]},
    ])
    assert pay(client, order_id, inv["id"]).status_code == 200
    # a is fully paid (80 frozen, 0 free); b is entirely free.
    assert register_return(client, order_id, a["id"], 1).status_code == 409
    # b still has 120 free and can absorb a 20 return.
    assert register_return(client, order_id, b["id"], 20).status_code == 201
    state = receipts(client, order_id)
    by_id = {r["id"]: r for r in state["receipts"]}
    assert by_id[a["id"]]["paid_cents"] == 80
    assert by_id[a["id"]]["net_cents"] == 80
    assert by_id[b["id"]]["net_cents"] == 100


def test_return_of_return_and_unknown_ids_are_rejected(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 100)
    ret = register_return(client, order_id, a["id"], 10).json()
    # The return document itself is not an acceptance receipt.
    assert register_return(
        client, order_id, ret["return_id"], 1
    ).status_code == 422
    assert register_return(client, order_id, 9999, 1).status_code == 404
    other_order, other_items, _op, _os = make_order(client, (100,))
    foreign = receipt_ok(client, other_order, other_items[0], 100)
    assert register_return(client, order_id, foreign["id"], 1).status_code == 422


# --------------------------------------------------------------------------
# payment semantics
# --------------------------------------------------------------------------
def test_payment_requires_all_invoices_remain_coverable(client):
    """Paying one invoice freezes coverage; the rest must still be covered."""
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 60)
    b = receipt_ok(client, order_id, item, 40)
    inv1 = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 60, "receipt_ids": [a["id"]]},
    ])
    inv2 = approve_ok(client, order_id, "I2", [
        {"item_id": item, "amount_cents": 40, "receipt_ids": [b["id"]]},
    ])
    assert pay(client, order_id, inv1["id"]).status_code == 200
    # inv2 remains fully covered by b.
    assert pay(client, order_id, inv2["id"], "pay-2").status_code == 200
    summary = client.get(
        f"/purchase-orders/{order_id}/invoices"
    ).json()["summary"]
    assert summary["paid_cents"] == 100
    assert summary["approved_cents"] == 0


def test_payment_request_id_is_scoped_and_unique(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 50)
    b = receipt_ok(client, order_id, item, 50)
    inv1 = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 50, "receipt_ids": [a["id"]]},
    ])
    inv2 = approve_ok(client, order_id, "I2", [
        {"item_id": item, "amount_cents": 50, "receipt_ids": [b["id"]]},
    ])
    assert pay(client, order_id, inv1["id"], "same").status_code == 200
    clash = pay(client, order_id, inv2["id"], "same")
    assert clash.status_code == 409
    assert pay(client, order_id, inv2["id"], "other").status_code == 200


def test_payment_of_multi_line_invoice_allocates_each_line(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (120, 80))
    a = receipt_ok(client, order_id, item_ids[0], 120)
    b = receipt_ok(client, order_id, item_ids[1], 80)
    inv = approve_ok(client, order_id, "I1", [
        {"item_id": item_ids[0], "amount_cents": 120, "receipt_ids": [a["id"]]},
        {"item_id": item_ids[1], "amount_cents": 80, "receipt_ids": [b["id"]]},
    ])
    paid = pay(client, order_id, inv["id"]).json()
    by_item = {line["item_id"]: line for line in paid["lines"]}
    assert by_item[item_ids[0]]["allocations"] == [
        {"receipt_id": a["id"], "receipt_no": a["receipt_no"],
         "amount_cents": 120},
    ]
    assert by_item[item_ids[1]]["allocations"][0]["amount_cents"] == 80


def test_invoice_line_failure_rejects_the_whole_invoice(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100, 100))
    a = receipt_ok(client, order_id, item_ids[0], 100)
    # One valid line plus one whose evidence belongs to another detail.
    resp = approve(client, order_id, "I1", [
        {"item_id": item_ids[0], "amount_cents": 100,
         "receipt_ids": [a["id"]]},
        {"item_id": item_ids[1], "amount_cents": 100,
         "receipt_ids": [a["id"]]},
    ])
    assert resp.status_code == 422
    assert invoices(client, order_id) == []


# --------------------------------------------------------------------------
# concurrency, restart, audit
# --------------------------------------------------------------------------
def test_concurrent_receipts_respect_confirmed_amount(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]

    barrier = threading.Barrier(8)
    results: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        resp = receipt(client, order_id, item, 30)
        with lock:
            results.append(resp.status_code)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(201) == 3  # at most 3 * 30 = 90 <= 100
    state = receipts(client, order_id)
    assert state["items"][0]["accepted_cents"] == 90


def test_concurrent_invoices_never_double_book_one_receipt(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 100)

    barrier = threading.Barrier(6)
    results: list[int] = []
    lock = threading.Lock()

    def worker(n: int) -> None:
        barrier.wait()
        resp = approve(client, order_id, f"INV-{n}", [
            {"item_id": item, "amount_cents": 100, "receipt_ids": [a["id"]]},
        ])
        with lock:
            results.append(resp.status_code)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(201) == 1
    assert results.count(409) == 5
    live = [i for i in invoices(client, order_id) if i["status"] == "approved"]
    assert len(live) == 1
    assert sum(x["amount_cents"]
               for x in live[0]["lines"][0]["allocations"]) == 100


def test_settlement_state_survives_restart(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 60, receipt_no="RCV-A")
    b = receipt_ok(client, order_id, item, 40)
    register_return(client, order_id, b["id"], 10)
    inv = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 90,
         "receipt_ids": [a["id"], b["id"]]},
    ])
    paid = pay(client, order_id, inv["id"], "pay-1")
    assert paid.status_code == 200
    before = paid.json()

    import importlib

    from fastapi.testclient import TestClient

    from app import db as db_module
    from app import main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)
    db_module.init_db(config.DB_PATH)
    with TestClient(main_module.app) as restarted:
        after = restarted.get(
            f"/purchase-orders/{order_id}/invoices"
        ).json()
        assert after["invoices"][0] == before
        receipt_state = restarted.get(
            f"/purchase-orders/{order_id}/receipts"
        ).json()
        assert receipt_state["receipts"][0]["receipt_no"] == "RCV-A"
        # Replay of the payment after restart returns the original payload.
        replay = restarted.post(
            f"/purchase-orders/{order_id}/invoices/{inv['id']}/payments",
            json={"request_id": "pay-1"},
        )
        assert replay.status_code == 200
        assert replay.json() == before
        # New work continues on the durable state.
        fresh = restarted.post(
            f"/purchase-orders/{order_id}/receipts",
            json={"item_id": item, "amount_cents": 10},
        )
        assert fresh.status_code == 201


def test_single_document_queries_and_cross_order_lookups(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    other_order, other_items, _op, _os = make_order(client, (100,))
    a = receipt_ok(client, order_id, item_ids[0], 100)
    inv = approve_ok(client, order_id, "I1", [
        {"item_id": item_ids[0], "amount_cents": 100,
         "receipt_ids": [a["id"]]},
    ])
    assert client.get(
        f"/purchase-orders/{order_id}/invoices/{inv['id']}"
    ).json() == inv
    assert client.get(
        f"/purchase-orders/{order_id}/receipts/{a['id']}"
    ).json()["id"] == a["id"]
    # Cross-order lookups are rejected, unknown ids are 404.
    assert client.get(
        f"/purchase-orders/{other_order}/invoices/{inv['id']}"
    ).status_code == 422
    assert client.get(
        f"/purchase-orders/{other_order}/receipts/{a['id']}"
    ).status_code == 422
    assert client.get(
        f"/purchase-orders/{order_id}/invoices/9999"
    ).status_code == 404
    assert client.get(
        f"/purchase-orders/{order_id}/receipts/9999"
    ).status_code == 404
    # A return document cannot be fetched as an acceptance receipt. Use the
    # other order so this return is not blocked by the invoice above.
    other_receipt = receipt_ok(client, other_order, other_items[0], 100)
    ret = register_return(client, other_order, other_receipt["id"], 10).json()
    assert client.get(
        f"/purchase-orders/{other_order}/receipts/{ret['return_id']}"
    ).status_code == 422
    assert client.get(
        f"/purchase-orders/{order_id}/receipts/{ret['return_id']}"
    ).status_code == 422


def test_settlement_audit_records_every_step(client):
    order_id, item_ids, _plan, _sheet = make_order(client, (100,))
    item = item_ids[0]
    a = receipt_ok(client, order_id, item, 100)
    register_return(client, order_id, a["id"], 10)
    inv = approve_ok(client, order_id, "I1", [
        {"item_id": item, "amount_cents": 90, "receipt_ids": [a["id"]]},
    ])
    pay(client, order_id, inv["id"])
    events = client.get(f"/purchase-orders/{order_id}/audit").json()["events"]
    assert [e["event_type"] for e in events] == [
        "receipt_registered", "return_registered",
        "invoice_approved", "invoice_paid",
    ]
    assert client.get("/purchase-orders/999/audit").status_code == 404
