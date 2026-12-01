"""Receipts, returns, invoice approval and payment registration.

Model
-----
* A **confirmed order detail** is one row of ``purchase_order_items`` (one
  confirmed order item). Its autoincrement id is the permanent ``item_id``
  that every later endpoint references. The confirmed amount stored there -
  not the live worksheet - is the ceiling for what may be accepted and
  invoiced, so cancelling the plan, reassigning its budget account or deleting
  the quotation row afterwards never invalidates an already-confirmed detail.
  Items written by earlier builds already carry such an id, so old orders
  participate without any backfill.

* An **order** (one confirmation, ``purchase_orders`` row) is the scope for
  warehouse and finance documents. Receipt numbers and invoice numbers are
  unique per order; a reference to another order is rejected.

* A **receipt** accepts a positive amount for exactly one order detail. A
  receipt's *net* is its original amount minus the returns registered against
  it. Returns are always registered against one specific receipt, are
  positive, and may be split over several calls; that receipt's net can never
  become negative. Across all receipts of a detail, acceptance minus returns
  may never exceed the confirmed amount. A return frees order quota which
  can be accepted again, but it never makes another receipt evidence for an
  already-approved invoice.

* An **invoice** is approved against one order and a unique invoice number. Each invoice line names a different confirmed detail, a positive amount and  the fixed list of receipts offered as evidence. Every receipt in that list
  must belong to the detail. An approved but unpaid invoice must be fully
  covered by splitting its amount across the receipts of that list.

* **Coverage** is one shared allocation problem: all approved unpaid invoice
  lines of an order must be simultaneously and fully covered, each receipt's
  capacity being its net minus the amounts already frozen by payments.
  Existing unpaid allocations may be re-assigned when a new approval or a
  return is recorded, but only if the whole set stays coverable; otherwise
  the request is rejected in full. Eligibility lists never grow later, so a
  new acceptance receipt can never become evidence for an approved invoice.

* **Payment** settles a whole invoice at once. The receipts actually used
  become ``paid`` allocations and are frozen: a later return cannot touch
  them, even when the same order detail has other receipts with free net.

Transactions: every mutation runs inside ``BEGIN IMMEDIATE`` under the process
write lock shared with worksheet and purchasing writes. All validation is
done before commit; any conflict rolls the whole request back. Balances and
allocations are derived from durable rows only, so a restart continues from
the same state.
"""
from __future__ import annotations

import json
import sqlite3

from .errors import Conflict, InvalidRequest, NotFound
from .settlement_models import (
    ApproveInvoiceRequest,
    CreateReceiptRequest,
    CreateReturnRequest,
    PayInvoiceRequest,
)


def _dump(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _audit(conn: sqlite3.Connection, order_id: int, event: str,
           payload) -> None:
    conn.execute(
        "INSERT INTO settlement_audit (order_id, event_type, payload_json) "
        "VALUES (?, ?, ?)",
        (order_id, event, _dump(payload)),
    )


# --------------------------------------------------------------------------
# loaders
# --------------------------------------------------------------------------
def _load_order(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT o.*, p.sheet_id, p.status AS plan_status
          FROM purchase_orders o
          JOIN purchase_plans p ON p.id = o.plan_id
         WHERE o.id = ?
        """,
        (order_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"purchase order {order_id} not found")
    return row


def _load_item(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT i.id, i.order_id, i.line_id, i.row_id, i.account_id,
               i.amount_cents, o.created_at
          FROM purchase_order_items i
          JOIN purchase_orders o ON o.id = i.order_id
         WHERE i.id = ?
        """,
        (item_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"order item {item_id} not found")
    return row


def _item_of_order(conn: sqlite3.Connection, order_id: int,
                   item_id: int) -> sqlite3.Row:
    item = _load_item(conn, item_id)
    if item["order_id"] != order_id:
        raise InvalidRequest(
            f"order item {item_id} does not belong to purchase order "
            f"{order_id}"
        )
    return item


def _load_receipt(conn: sqlite3.Connection, receipt_id: int) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT e.id, e.receipt_document_id, e.item_id, e.kind,
               e.return_of_receipt_id, e.quantity_cents, e.created_at,
               d.order_id, d.receipt_no, d.kind AS document_kind
          FROM receipt_entries e
          JOIN receipt_documents d ON d.id = e.receipt_document_id
         WHERE e.id = ?
        """,
        (receipt_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"receipt {receipt_id} not found")
    return row


def _receipt_of_order(conn: sqlite3.Connection, order_id: int,
                      receipt_id: int) -> sqlite3.Row:
    receipt = _load_receipt(conn, receipt_id)
    if receipt["order_id"] != order_id:
        raise InvalidRequest(
            f"receipt {receipt_id} does not belong to purchase order "
            f"{order_id}"
        )
    return receipt


def _load_invoice(conn: sqlite3.Connection, invoice_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM invoice_documents WHERE id=?", (invoice_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"invoice {invoice_id} not found")
    return row


def _invoice_of_order(conn: sqlite3.Connection, order_id: int,
                      invoice_id: int) -> sqlite3.Row:
    invoice = _load_invoice(conn, invoice_id)
    if invoice["order_id"] != order_id:
        raise InvalidRequest(
            f"invoice {invoice_id} does not belong to purchase order "
            f"{order_id}"
        )
    return invoice


# --------------------------------------------------------------------------
# receipt accounting
# --------------------------------------------------------------------------
def _paid_by_receipt(conn: sqlite3.Connection,
                     order_id: int) -> dict[int, int]:
    rows = conn.execute(
        """
        SELECT a.receipt_id, SUM(a.amount_cents) AS n
          FROM invoice_line_allocations a
          JOIN receipt_entries e ON e.id = a.receipt_id
          JOIN receipt_documents d ON d.id = e.receipt_document_id
         WHERE d.order_id = ? AND a.role = 'paid'
         GROUP BY a.receipt_id
        """,
        (order_id,),
    ).fetchall()
    return {r["receipt_id"]: r["n"] for r in rows}


def _returned_by_receipt(conn: sqlite3.Connection,
                         order_id: int) -> dict[int, int]:
    rows = conn.execute(
        """
        SELECT e.return_of_receipt_id AS receipt_id,
               SUM(e.quantity_cents) AS n
          FROM receipt_entries e
          JOIN receipt_documents d ON d.id = e.receipt_document_id
         WHERE d.order_id = ? AND e.kind = 'return'
         GROUP BY e.return_of_receipt_id
        """,
        (order_id,),
    ).fetchall()
    return {r["receipt_id"]: r["n"] for r in rows}


def _receipt_stats(conn: sqlite3.Connection, order_id: int) -> list[dict]:
    """Every acceptance receipt of the order, with returns and capacity."""
    returns_by_receipt: dict[int, list[dict]] = {}
    for row in conn.execute(
        """
        SELECT r.id, r.return_of_receipt_id, r.quantity_cents, r.created_at,
               d.receipt_no
          FROM receipt_entries r
          JOIN receipt_documents d ON d.id = r.receipt_document_id
         WHERE d.order_id = ? AND r.kind = 'return'
         ORDER BY r.id
        """,
        (order_id,),
    ).fetchall():
        returns_by_receipt.setdefault(row["return_of_receipt_id"], []).append({
            "id": row["id"],
            "return_no": row["receipt_no"],
            "amount_cents": row["quantity_cents"],
            "created_at": row["created_at"],
        })

    paid = _paid_by_receipt(conn, order_id)
    out = []
    for row in conn.execute(
        """
        SELECT e.id, e.item_id, e.quantity_cents, e.created_at,
               d.receipt_no, d.id AS document_id,
               i.row_id, i.amount_cents AS item_amount_cents
          FROM receipt_entries e
          JOIN receipt_documents d ON d.id = e.receipt_document_id
          JOIN purchase_order_items i ON i.id = e.item_id
         WHERE d.order_id = ? AND e.kind = 'receipt'
         ORDER BY e.id
        """,
        (order_id,),
    ).fetchall():
        returns = returns_by_receipt.get(row["id"], [])
        returned = sum(r["amount_cents"] for r in returns)
        net = row["quantity_cents"] - returned
        paid_cents = paid.get(row["id"], 0)
        out.append({
            "id": row["id"],
            "receipt_no": row["receipt_no"],
            "document_id": row["document_id"],
            "order_id": order_id,
            "item_id": row["item_id"],
            "row_id": row["row_id"],
            "confirmed_cents": row["item_amount_cents"],
            # Amount written on the acceptance document.
            "original_cents": row["quantity_cents"],
            # Sum of all returns registered against this receipt.
            "returned_cents": returned,
            # Acceptance minus returns for this one receipt.
            "net_cents": net,
            # Amount frozen by registered payments (never releasable).
            "paid_cents": paid_cents,
            # Capacity still free for coverage / new evidence use.
            "available_cents": net - paid_cents,
            "created_at": row["created_at"],
            "returns": returns,
        })
    return out


def _receipt_payload(conn: sqlite3.Connection, order_id: int,
                     receipt_id: int) -> dict:
    for receipt in _receipt_stats(conn, order_id):
        if receipt["id"] == receipt_id:
            return receipt
    raise NotFound(f"receipt {receipt_id} is not an acceptance receipt")


def _item_totals(conn: sqlite3.Connection, item_id: int) -> tuple[int, int]:
    accepted = conn.execute(
        "SELECT COALESCE(SUM(quantity_cents), 0) AS n "
        "FROM receipt_entries WHERE item_id=? AND kind='receipt'",
        (item_id,),
    ).fetchone()["n"]
    returned = conn.execute(
        "SELECT COALESCE(SUM(quantity_cents), 0) AS n "
        "FROM receipt_entries WHERE item_id=? AND kind='return'",
        (item_id,),
    ).fetchone()["n"]
    return accepted, returned


def _next_document_no(conn: sqlite3.Connection, order_id: int,
                      prefix: str) -> str:
    seq = 1
    while True:
        candidate = f"{prefix}-{seq:05d}"
        if not conn.execute(
            "SELECT 1 FROM receipt_documents WHERE order_id=? AND receipt_no=?",
            (order_id, candidate),
        ).fetchone():
            return candidate
        seq += 1


def _document_no(conn: sqlite3.Connection, order_id: int, prefix: str,
                 provided: str | None) -> str:
    if provided is None:
        return _next_document_no(conn, order_id, prefix)
    if conn.execute(
        "SELECT 1 FROM receipt_documents WHERE order_id=? AND receipt_no=?",
        (order_id, provided),
    ).fetchone():
        raise Conflict(
            f"document number {provided!r} already exists for purchase "
            f"order {order_id}"
        )
    return provided


# --------------------------------------------------------------------------
# receipts and returns
# --------------------------------------------------------------------------
def create_receipt(conn: sqlite3.Connection, order_id: int,
                   req: CreateReceiptRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        _load_order(conn, order_id)
        item = _item_of_order(conn, order_id, req.item_id)

        accepted, returned = _item_totals(conn, item["id"])
        net = accepted - returned
        remaining = item["amount_cents"] - net
        if req.amount_cents > remaining:
            raise Conflict(
                f"acceptance of {req.amount_cents} exceeds the confirmed "
                f"remaining amount {remaining} of order item {item['id']} "
                f"(confirmed {item['amount_cents']}, already accepted "
                f"{accepted}, returned {returned} cents)"
            )

        receipt_no = _document_no(conn, order_id, "RCV", req.receipt_no)
        cur = conn.execute(
            "INSERT INTO receipt_documents (order_id, receipt_no, kind) "
            "VALUES (?, ?, 'receipt')",
            (order_id, receipt_no),
        )
        document_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO receipt_entries "
            "(receipt_document_id, item_id, kind, quantity_cents) "
            "VALUES (?, ?, 'receipt', ?)",
            (document_id, item["id"], req.amount_cents),
        )
        receipt_id = cur.lastrowid
        _audit(conn, order_id, "receipt_registered", {
            "receipt_id": receipt_id,
            "receipt_no": receipt_no,
            "item_id": item["id"],
            "amount_cents": req.amount_cents,
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return _receipt_payload(conn, order_id, receipt_id)


def register_return(conn: sqlite3.Connection, order_id: int, receipt_id: int,
                    req: CreateReturnRequest) -> dict:
    """Register a positive return against one specific acceptance receipt."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        _load_order(conn, order_id)
        receipt = _receipt_of_order(conn, order_id, receipt_id)
        if receipt["kind"] != "receipt":
            raise InvalidRequest(
                f"{receipt_id} is a return document, not an acceptance receipt"
            )
        if receipt["document_kind"] != "receipt":
            raise InvalidRequest(
                f"{receipt_id} is a return document, not an acceptance receipt"
            )

        returned = conn.execute(
            "SELECT COALESCE(SUM(quantity_cents), 0) AS n "
            "FROM receipt_entries "
            "WHERE return_of_receipt_id=? AND kind='return'",
            (receipt_id,),
        ).fetchone()["n"]
        paid = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS n "
            "FROM invoice_line_allocations "
            "WHERE receipt_id=? AND role='paid'",
            (receipt_id,),
        ).fetchone()["n"]
        # A return may only consume this receipt's free net. Amounts already
        # used for payment are frozen even if other receipts of the same
        # order detail still have free capacity.
        free = receipt["quantity_cents"] - returned - paid
        if req.amount_cents > free:
            raise Conflict(
                f"return of {req.amount_cents} exceeds the free net {free} "
                f"of receipt {receipt_id} (original "
                f"{receipt['quantity_cents']}, already returned {returned}, "
                f"used for payment {paid} cents)"
            )

        return_no = _document_no(conn, order_id, "RTN", req.return_no)
        cur = conn.execute(
            "INSERT INTO receipt_documents (order_id, receipt_no, kind) "
            "VALUES (?, ?, 'return')",
            (order_id, return_no),
        )
        document_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO receipt_entries "
            "(receipt_document_id, item_id, kind, return_of_receipt_id, "
            " quantity_cents) VALUES (?, ?, 'return', ?, ?)",
            (document_id, receipt["item_id"], receipt_id, req.amount_cents),
        )
        return_entry_id = cur.lastrowid

        # A return shrinks this receipt's capacity and can invalidate unpaid
        # invoice coverage. All unpaid invoices must remain simultaneously
        # coverable or the whole return is rejected.
        _recompute_unpaid_coverage(conn, order_id)
        _audit(conn, order_id, "return_registered", {
            "receipt_id": receipt_id,
            "return_id": return_entry_id,
            "return_no": return_no,
            "item_id": receipt["item_id"],
            "amount_cents": req.amount_cents,
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return {
        "order_id": order_id,
        "receipt_id": receipt_id,
        "return_id": return_entry_id,
        "return_no": return_no,
        "item_id": receipt["item_id"],
        "amount_cents": req.amount_cents,
        "receipt": _receipt_payload(conn, order_id, receipt_id),
    }


def list_receipts(conn: sqlite3.Connection, order_id: int) -> dict:
    _load_order(conn, order_id)
    receipts = _receipt_stats(conn, order_id)
    items = []
    for item in conn.execute(
        "SELECT * FROM purchase_order_items WHERE order_id=? ORDER BY id",
        (order_id,),
    ).fetchall():
        accepted, returned = _item_totals(conn, item["id"])
        net = accepted - returned
        items.append({
            "item_id": item["id"],
            "line_id": item["line_id"],
            "row_id": item["row_id"],
            "account_id": item["account_id"],
            "confirmed_cents": item["amount_cents"],
            "accepted_cents": accepted,
            "returned_cents": returned,
            # Acceptance minus returns for the whole order detail.
            "net_cents": net,
            "remaining_to_receive_cents": item["amount_cents"] - net,
        })
    return {"order_id": order_id, "receipts": receipts, "items": items}


# --------------------------------------------------------------------------
# coverage solver
# --------------------------------------------------------------------------
class _Dinic:
    """Small integer max-flow, used to solve invoice receipt coverage."""

    def __init__(self, n: int) -> None:
        self.graph: list[list[list[int]]] = [[] for _ in range(n)]

    def add(self, u: int, v: int, cap: int) -> list[int]:
        forward = [v, cap, len(self.graph[v])]
        reverse = [u, 0, len(self.graph[u])]
        self.graph[u].append(forward)
        self.graph[v].append(reverse)
        return forward

    def _bfs(self, s: int, t: int) -> bool:
        self.level = [-1] * len(self.graph)
        self.level[s] = 0
        queue = [s]
        for u in queue:
            for edge in self.graph[u]:
                v, cap, _rev = edge
                if cap > 0 and self.level[v] < 0:
                    self.level[v] = self.level[u] + 1
                    queue.append(v)
        return self.level[t] >= 0

    def _dfs(self, u: int, t: int, pushed: int) -> int:
        if u == t:
            return pushed
        while self.it[u] < len(self.graph[u]):
            edge = self.graph[u][self.it[u]]
            v, cap, rev = edge
            if cap > 0 and self.level[v] == self.level[u] + 1:
                got = self._dfs(v, t, min(pushed, cap))
                if got:
                    edge[1] -= got
                    self.graph[v][rev][1] += got
                    return got
            self.it[u] += 1
        return 0

    def max_flow(self, s: int, t: int) -> int:
        total = 0
        while self._bfs(s, t):
            self.it = [0] * len(self.graph)
            while True:
                got = self._dfs(s, t, 1 << 62)
                if not got:
                    break
                total += got
        return total


def _unpaid_lines(conn: sqlite3.Connection,
                  order_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT il.id, il.invoice_id, il.item_id, il.amount_cents
          FROM invoice_lines il
          JOIN invoice_documents d ON d.id = il.invoice_id
         WHERE d.order_id = ? AND d.status = 'approved'
         ORDER BY il.id
        """,
        (order_id,),
    ).fetchall()


def _solve_coverage(conn: sqlite3.Connection,
                    order_id: int) -> tuple[list[dict], bool]:
    """Allocate every approved unpaid invoice line over its eligible receipts.

    Returns ``(assignments, feasible)``. Each assignment is
    ``{"line_id", "receipt_id", "amount_cents"}``. Paid allocations are fixed
    and reduce receipt capacity, but are never disturbed.
    """
    lines = _unpaid_lines(conn, order_id)
    if not lines:
        return [], True

    eligibility = {
        (row["invoice_line_id"], row["receipt_id"])
        for row in conn.execute(
            """
            SELECT r.invoice_line_id, r.receipt_id
              FROM invoice_line_receipts r
              JOIN invoice_lines il ON il.id = r.invoice_line_id
              JOIN invoice_documents d ON d.id = il.invoice_id
             WHERE d.order_id = ? AND d.status = 'approved'
            """,
            (order_id,),
        ).fetchall()
    }
    receipts = {r["id"]: r for r in _receipt_stats(conn, order_id)}
    paid = _paid_by_receipt(conn, order_id)
    capacities = {
        rid: r["net_cents"] - paid.get(rid, 0) for rid, r in receipts.items()
    }

    line_index = {line["id"]: i for i, line in enumerate(lines)}
    receipt_ids = sorted(receipts)
    receipt_index = {rid: i for i, rid in enumerate(receipt_ids)}
    n_lines = len(lines)
    n_receipts = len(receipt_ids)
    source = 0
    sink = 1 + n_lines + n_receipts
    flow = _Dinic(sink + 1)

    demand = sum(line["amount_cents"] for line in lines)
    inf = demand + 1
    edge_refs: list[tuple[list[int], int, int]] = []
    for line in lines:
        i = line_index[line["id"]]
        flow.add(source, 1 + i, line["amount_cents"])
        for rid in receipt_ids:
            if (line["id"], rid) not in eligibility:
                continue
            if capacities.get(rid, 0) <= 0:
                continue
            edge = flow.add(1 + i, 1 + n_lines + receipt_index[rid], inf)
            edge_refs.append((edge, line["id"], rid))
    for rid in receipt_ids:
        capacity = capacities.get(rid, 0)
        if capacity > 0:
            flow.add(1 + n_lines + receipt_index[rid], sink, capacity)

    sent = flow.max_flow(source, sink)
    if sent != demand:
        return [], False

    assignments = []
    for edge, line_id, rid in edge_refs:
        # ``edge`` is the forward edge; its remaining capacity is edge[1].
        used = inf - edge[1]
        if used > 0:
            assignments.append({
                "line_id": line_id,
                "receipt_id": rid,
                "amount_cents": used,
            })
    return assignments, True


def _delete_unpaid_allocations(conn: sqlite3.Connection,
                               order_id: int) -> None:
    conn.execute(
        """
        DELETE FROM invoice_line_allocations
         WHERE role = 'approved' AND invoice_line_id IN (
             SELECT il.id FROM invoice_lines il
               JOIN invoice_documents d ON d.id = il.invoice_id
              WHERE d.order_id = ? AND d.status = 'approved'
         )
        """,
        (order_id,),
    )


def _recompute_unpaid_coverage(conn: sqlite3.Connection,
                               order_id: int) -> list[dict]:
    """Reassign every unpaid invoice's coverage atomically."""
    _delete_unpaid_allocations(conn, order_id)
    assignments, feasible = _solve_coverage(conn, order_id)
    if not feasible:
        raise Conflict(
            "the operation would leave at least one approved unpaid invoice "
            "without full receipt coverage"
        )
    for row in assignments:
        conn.execute(
            "INSERT INTO invoice_line_allocations "
            "(invoice_line_id, receipt_id, role, amount_cents) "
            "VALUES (?, ?, 'approved', ?)",
            (row["line_id"], row["receipt_id"], row["amount_cents"]),
        )
    return assignments


# --------------------------------------------------------------------------
# invoices
# --------------------------------------------------------------------------
def approve_invoice(conn: sqlite3.Connection, order_id: int,
                    req: ApproveInvoiceRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        _load_order(conn, order_id)
        if conn.execute(
            "SELECT 1 FROM invoice_documents WHERE order_id=? AND invoice_no=?",
            (order_id, req.invoice_no),
        ).fetchone():
            raise Conflict(
                f"invoice number {req.invoice_no!r} was already used for "
                f"purchase order {order_id}"
            )

        resolved = []
        for line in req.lines:
            item = _item_of_order(conn, order_id, line.item_id)
            receipts = []
            for rid in line.receipt_ids:
                receipt = _receipt_of_order(conn, order_id, rid)
                if receipt["kind"] != "receipt":
                    raise InvalidRequest(
                        f"receipt {rid} is a return, not an acceptance receipt"
                    )
                if receipt["item_id"] != item["id"]:
                    raise InvalidRequest(
                        f"receipt {rid} does not belong to order item "
                        f"{item['id']}"
                    )
                receipts.append(rid)
            resolved.append((line, item, receipts))

        total = sum(line.amount_cents for line, _item, _r in resolved)
        cur = conn.execute(
            "INSERT INTO invoice_documents "
            "(order_id, invoice_no, total_cents, status) "
            "VALUES (?, ?, ?, 'approved')",
            (order_id, req.invoice_no, total),
        )
        invoice_id = cur.lastrowid
        for line, item, receipts in resolved:
            cur = conn.execute(
                "INSERT INTO invoice_lines (invoice_id, item_id, amount_cents) "
                "VALUES (?, ?, ?)",
                (invoice_id, item["id"], line.amount_cents),
            )
            line_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO invoice_line_receipts "
                "(invoice_line_id, receipt_id) VALUES (?, ?)",
                [(line_id, rid) for rid in receipts],
            )

        # All unpaid invoices, including this new one, must be simultaneously
        # coverable; otherwise the whole approval is rejected.
        _recompute_unpaid_coverage(conn, order_id)
        _audit(conn, order_id, "invoice_approved", {
            "invoice_id": invoice_id,
            "invoice_no": req.invoice_no,
            "total_cents": total,
            "lines": [
                {"item_id": item["id"], "amount_cents": line.amount_cents,
                 "receipt_ids": receipts}
                for line, item, receipts in resolved
            ],
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return _invoice_payload(conn, invoice_id)


def void_invoice(conn: sqlite3.Connection, order_id: int,
                 invoice_id: int) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        invoice = _invoice_of_order(conn, order_id, invoice_id)
        if invoice["status"] == "paid":
            raise Conflict(
                f"invoice {invoice_id} is paid and cannot be voided"
            )
        if invoice["status"] == "voided":
            raise Conflict(f"invoice {invoice_id} is already voided")
        conn.execute(
            "UPDATE invoice_documents SET status='voided', "
            "voided_at=datetime('now') WHERE id=?",
            (invoice_id,),
        )
        # Removing an unpaid invoice only frees capacity; recomputing keeps
        # the remaining invoices' allocations explicit and consistent.
        _recompute_unpaid_coverage(conn, order_id)
        _audit(conn, order_id, "invoice_voided", {
            "invoice_id": invoice_id,
            "invoice_no": invoice["invoice_no"],
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return _invoice_payload(conn, invoice_id)


def pay_invoice(conn: sqlite3.Connection, order_id: int, invoice_id: int,
                req: PayInvoiceRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        invoice = _invoice_of_order(conn, order_id, invoice_id)
        if invoice["status"] == "paid":
            # Registering the same invoice's payment again returns the original
            # result verbatim; no allocation or capacity changes.
            payload = json.loads(invoice["payment_json"])
            conn.execute("COMMIT")
            return payload
        if invoice["status"] == "voided":
            raise Conflict(
                f"invoice {invoice_id} is voided and cannot be paid"
            )
        if conn.execute(
            "SELECT 1 FROM invoice_documents "
            "WHERE order_id=? AND payment_request_id=? AND id<>?",
            (order_id, req.request_id, invoice_id),
        ).fetchone():
            raise Conflict(
                f"payment request id {req.request_id!r} was already used "
                f"for another invoice of purchase order {order_id}"
            )

        # Jointly solve coverage for every unpaid invoice of the order, so
        # paying this one provably leaves the rest fully coverable.
        _recompute_unpaid_coverage(conn, order_id)

        approved = conn.execute(
            """
            SELECT * FROM invoice_line_allocations
             WHERE role='approved' AND invoice_line_id IN (
                 SELECT id FROM invoice_lines WHERE invoice_id=?
             )
             ORDER BY id
            """,
            (invoice_id,),
        ).fetchall()
        # Freeze the actual receipts used: replace this invoice's approved
        # coverage with fixed ``paid`` allocations.
        conn.execute(
            """
            DELETE FROM invoice_line_allocations
             WHERE role='approved' AND invoice_line_id IN (
                 SELECT id FROM invoice_lines WHERE invoice_id=?
             )
            """,
            (invoice_id,),
        )
        for row in approved:
            conn.execute(
                "INSERT INTO invoice_line_allocations "
                "(invoice_line_id, receipt_id, role, amount_cents) "
                "VALUES (?, ?, 'paid', ?)",
                (row["invoice_line_id"], row["receipt_id"],
                 row["amount_cents"]),
            )
        # Mark the invoice paid first so the payload reports its paid-state
        # allocations and status; the snapshot is then stored for replays.
        conn.execute(
            "UPDATE invoice_documents SET status='paid', "
            "paid_at=datetime('now'), payment_request_id=? WHERE id=?",
            (req.request_id, invoice_id),
        )
        payload = _invoice_payload(conn, invoice_id)
        conn.execute(
            "UPDATE invoice_documents SET payment_json=? WHERE id=?",
            (_dump(payload), invoice_id),
        )
        _audit(conn, order_id, "invoice_paid", {
            "invoice_id": invoice_id,
            "invoice_no": invoice["invoice_no"],
            "request_id": req.request_id,
            "allocations": [
                {"invoice_line_id": row["invoice_line_id"],
                 "receipt_id": row["receipt_id"],
                 "amount_cents": row["amount_cents"]}
                for row in approved
            ],
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return payload


def _invoice_payload(conn: sqlite3.Connection, invoice_id: int) -> dict:
    invoice = _load_invoice(conn, invoice_id)
    lines = conn.execute(
        """
        SELECT il.id, il.item_id, il.amount_cents, i.row_id
          FROM invoice_lines il
          JOIN purchase_order_items i ON i.id = il.item_id
         WHERE il.invoice_id = ?
         ORDER BY il.id
        """,
        (invoice_id,),
    ).fetchall()
    role = "paid" if invoice["status"] == "paid" else "approved"
    out_lines = []
    for line in lines:
        receipt_ids = [
            r["receipt_id"] for r in conn.execute(
                "SELECT receipt_id FROM invoice_line_receipts "
                "WHERE invoice_line_id=? ORDER BY receipt_id",
                (line["id"],),
            ).fetchall()
        ]
        allocations = []
        if invoice["status"] in ("approved", "paid"):
            for row in conn.execute(
                """
                SELECT a.receipt_id, a.amount_cents, d.receipt_no
                  FROM invoice_line_allocations a
                  JOIN receipt_entries e ON e.id = a.receipt_id
                  JOIN receipt_documents d ON d.id = e.receipt_document_id
                 WHERE a.invoice_line_id = ? AND a.role = ?
                 ORDER BY a.id
                """,
                (line["id"], role),
            ).fetchall():
                allocations.append({
                    "receipt_id": row["receipt_id"],
                    "receipt_no": row["receipt_no"],
                    "amount_cents": row["amount_cents"],
                })
        out_lines.append({
            "id": line["id"],
            "item_id": line["item_id"],
            "row_id": line["row_id"],
            "amount_cents": line["amount_cents"],
            # The fixed evidence list supplied at approval.
            "receipt_ids": receipt_ids,
            "allocations": allocations,
        })
    return {
        "id": invoice["id"],
        "order_id": invoice["order_id"],
        "invoice_no": invoice["invoice_no"],
        "status": invoice["status"],
        "total_cents": invoice["total_cents"],
        "approved_at": invoice["approved_at"],
        "voided_at": invoice["voided_at"],
        "paid_at": invoice["paid_at"],
        "payment_request_id": invoice["payment_request_id"],
        "lines": out_lines,
    }


def get_invoice(conn: sqlite3.Connection, order_id: int,
                invoice_id: int) -> dict:
    _invoice_of_order(conn, order_id, invoice_id)
    return _invoice_payload(conn, invoice_id)


def get_receipt(conn: sqlite3.Connection, order_id: int,
                receipt_id: int) -> dict:
    receipt = _receipt_of_order(conn, order_id, receipt_id)
    if receipt["kind"] != "receipt":
        raise InvalidRequest(
            f"{receipt_id} is a return document, not an acceptance receipt"
        )
    return _receipt_payload(conn, order_id, receipt_id)


def list_invoices(conn: sqlite3.Connection, order_id: int) -> dict:
    _load_order(conn, order_id)
    ids = [
        r["id"] for r in conn.execute(
            "SELECT id FROM invoice_documents WHERE order_id=? ORDER BY id",
            (order_id,),
        ).fetchall()
    ]
    invoices = [_invoice_payload(conn, iid) for iid in ids]
    return {
        "order_id": order_id,
        "invoices": invoices,
        # Convenience roll-up for finance: statuses and paid coverage.
        "summary": {
            "approved_cents": sum(
                i["total_cents"] for i in invoices
                if i["status"] == "approved"
            ),
            "paid_cents": sum(
                i["total_cents"] for i in invoices if i["status"] == "paid"
            ),
            "voided_cents": sum(
                i["total_cents"] for i in invoices if i["status"] == "voided"
            ),
        },
    }


def get_order(conn: sqlite3.Connection, order_id: int) -> dict:
    order = _load_order(conn, order_id)
    items = []
    for item in conn.execute(
        "SELECT * FROM purchase_order_items WHERE order_id=? ORDER BY id",
        (order_id,),
    ).fetchall():
        accepted, returned = _item_totals(conn, item["id"])
        items.append({
            # Permanent identifier later receipt / invoice calls reference.
            "item_id": item["id"],
            "line_id": item["line_id"],
            "row_id": item["row_id"],
            "account_id": item["account_id"],
            "confirmed_cents": item["amount_cents"],
            "accepted_cents": accepted,
            "returned_cents": returned,
            "net_cents": accepted - returned,
            "remaining_to_receive_cents": item["amount_cents"]
                                           - (accepted - returned),
        })
    return {
        "id": order["id"],
        "plan_id": order["plan_id"],
        "sheet_id": order["sheet_id"],
        "request_id": order["request_id"],
        "total_cents": order["total_cents"],
        "plan_revision": order["plan_revision"],
        "created_at": order["created_at"],
        "plan_status": order["plan_status"],
        "items": items,
    }


def settlement_audit(conn: sqlite3.Connection, order_id: int,
                     after_id: int = 0, limit: int = 500) -> dict:
    _load_order(conn, order_id)
    limit = max(1, min(limit, 500))
    rows = conn.execute(
        "SELECT * FROM settlement_audit WHERE order_id=? AND id>? "
        "ORDER BY id LIMIT ?",
        (order_id, after_id, limit),
    ).fetchall()
    events = [
        {
            "id": r["id"],
            "event_type": r["event_type"],
            "created_at": r["created_at"],
            "payload": json.loads(r["payload_json"]),
        }
        for r in rows
    ]
    return {
        "order_id": order_id,
        "events": events,
        "next_after_id": events[-1]["id"] if events else None,
    }
