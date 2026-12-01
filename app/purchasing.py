"""Purchasing plans: budget reservations, order confirmation and refresh.

Terminology
-----------
* A **budget account** has a fixed ``limit_cents``. It is shared by every
  plan. Its *committed* total is the sum of confirmed order items; its
  *reserved* total is the sum of every active plan line's remaining
  (not yet ordered) reservation. Invariant, checked at every mutation::

      committed_cents + reserved_cents <= limit_cents

* A **plan** is created against one worksheet revision, one amount column
  and a set of selected rows. Each selected row is identified by its permanent
  ``sheet_rows.id`` (never by line number), gets exactly one line and is
  assigned one budget account. The quoted total for a line is the calculated,
  strictly positive integer value of the amount column at that revision. A
  plan is created only if all of its reservations fit.

* **Confirming orders** moves part of a line's reservation into committed
  spend on the line's account. Before anything is written, every item is
  checked against the row's current worksheet state: the row must still
  exist and the calculated amount must still equal the total the line's
  reservation was based on. Layout-only edits do not change that calculated
  amount, so they do not block ordering.

* **Refresh** re-reads the current sheet. For every still-existing selected
  row the new reservation is ``current_total - already_ordered_on_line``
  when that difference is positive, zero otherwise. Removed rows release
  their remaining reservation; a row inserted later never inherits a removed
  line. All balance checks are made against the post-change balances, so
  budget freed within the same refresh can be reused. Any failure leaves the
  plan untouched.

* **Cancel** releases every remaining reservation; confirmed spend stays.

Transactions / concurrency: every mutation runs under the process write lock
inside ``BEGIN IMMEDIATE`` and computes all deltas before writing anything, so
a conflict leaves no partial change. The worksheet schema bumps each active
plan's revision in the same transaction as a sheet batch, so plan writes and
quote edits are serialised and yield a serialisable outcome.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from .errors import (
    BudgetExceeded,
    Conflict,
    IdempotencyConflict,
    InvalidRequest,
    NotFound,
    PlanStateConflict,
    QuoteConflict,
    RevisionConflict,
)
from .purchasing_models import (
    CancelPlanRequest,
    ConfirmOrdersRequest,
    CreateAccountRequest,
    CreatePlanRequest,
    ReassignRequest,
    RefreshPlanRequest,
)

PAGE_SIZE = 500


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _dump(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _audit(conn: sqlite3.Connection, plan_id: int | None, event: str,
           payload) -> None:
    conn.execute(
        "INSERT INTO purchase_audit (plan_id, event_type, payload_json) "
        "VALUES (?, ?, ?)",
        (plan_id, event, _dump(payload)),
    )


def _integer_cell_value(conn: sqlite3.Connection, sheet_id: int,
                        row_id: int, column: str) -> int:
    """Calculated integer value of one cell; blanks read as zero.

    Non-integer or erroring values (``#REF`` / ``#CYCLE``) are not valid quote
    amounts and are reported as ``None`` by :func:`_calculated_total`.
    """
    cell = conn.execute(
        "SELECT kind, int_value, computed_value, error FROM cells "
        "WHERE sheet_id=? AND row_id=? AND col_name=?",
        (sheet_id, row_id, column),
    ).fetchone()
    if cell is None:
        return 0
    if cell["kind"] == "integer":
        return cell["int_value"]
    if cell["error"] is not None:
        raise InvalidRequest(
            f"row {row_id} column {column!r} is {cell['error']}"
        )
    if cell["computed_value"] is None:
        raise InvalidRequest(
            f"row {row_id} column {column!r} has no calculated value"
        )
    return cell["computed_value"]


def _calculated_total(conn: sqlite3.Connection, sheet_id: int,
                      row_id: int, column: str) -> int | None:
    """Calculated amount, or None when the value cannot be a quote.

    Per the specification only a strictly positive integer qualifies.
    """
    try:
        value = _integer_cell_value(conn, sheet_id, row_id, column)
    except InvalidRequest:
        return None
    if value is None or value <= 0:
        return None
    return value


def _row_alive(conn: sqlite3.Connection, sheet_id: int,
               row_id: int) -> bool:
    row = conn.execute(
        "SELECT deleted, sheet_id FROM sheet_rows WHERE id=?",
        (row_id,),
    ).fetchone()
    return (
        row is not None
        and row["sheet_id"] == sheet_id
        and not row["deleted"]
    )


def _positions(conn: sqlite3.Connection, sheet_id: int) -> dict[int, int]:
    return {
        r["id"]: r["position"]
        for r in conn.execute(
            "SELECT id, position FROM sheet_rows "
            "WHERE sheet_id=? AND deleted=0",
            (sheet_id,),
        ).fetchall()
    }


def _load_sheet(conn: sqlite3.Connection, sheet_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, columns_json, revision, kind FROM sheets WHERE id=?",
        (sheet_id,),
    ).fetchone()
    if row is None or row["kind"] != "official":
        # Purchase plans only ever price against the shared official sheet;
        # a draft's private working copy is not a valid plan target.
        raise NotFound(f"sheet {sheet_id} not found")
    return row


def _load_account(conn: sqlite3.Connection,
                  account_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM budget_accounts WHERE id=?", (account_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"budget account {account_id} not found")
    return row


def _load_plan(conn: sqlite3.Connection, plan_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM purchase_plans WHERE id=?", (plan_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"purchase plan {plan_id} not found")
    return row


def _require_active(plan: sqlite3.Row) -> None:
    if plan["status"] != "active":
        raise PlanStateConflict(f"plan {plan['id']} is {plan['status']}")


def _check_revision(plan: sqlite3.Row, revision: int | None) -> None:
    if revision is not None and revision != plan["revision"]:
        raise RevisionConflict(
            f"plan revision {revision} is stale; current is {plan['revision']}"
        )


def _reserved_by_account(conn: sqlite3.Connection,
                         account_id: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(l.reserved_cents), 0) AS total
        FROM purchase_plan_lines l
        JOIN purchase_plans p ON p.id = l.plan_id
        WHERE p.status='active' AND l.account_id=?
        """,
        (account_id,),
    ).fetchone()
    return row["total"]


def _committed_by_account(conn: sqlite3.Connection,
                          account_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) AS total "
        "FROM purchase_order_items WHERE account_id=?",
        (account_id,),
    ).fetchone()
    return row["total"]


def _ordered_by_line(conn: sqlite3.Connection, line_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) AS total "
        "FROM purchase_order_items WHERE line_id=?",
        (line_id,),
    ).fetchone()
    return row["total"]


def _ensure_within_limit(conn: sqlite3.Connection, account_id: int) -> None:
    account = _load_account(conn, account_id)
    committed = _committed_by_account(conn, account_id)
    reserved = _reserved_by_account(conn, account_id)
    if committed + reserved > account["limit_cents"]:
        raise BudgetExceeded(
            f"budget account {account['code']!r} would exceed its limit: "
            f"committed {committed} + reserved {reserved} > "
            f"limit {account['limit_cents']} (cents)"
        )


def _line_rows(conn: sqlite3.Connection, plan_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM purchase_plan_lines WHERE plan_id=? ORDER BY id",
        (plan_id,),
    ).fetchall()


def _account_payload(conn: sqlite3.Connection, account: sqlite3.Row) -> dict:
    committed = _committed_by_account(conn, account["id"])
    reserved = _reserved_by_account(conn, account["id"])
    return {
        "id": account["id"],
        "code": account["code"],
        "name": account["name"],
        "limit_cents": account["limit_cents"],
        "reserved_cents": reserved,
        "committed_cents": committed,
        "available_cents": account["limit_cents"] - committed - reserved,
    }


def _plan_summary(conn: sqlite3.Connection, plan: sqlite3.Row) -> dict:
    account_ids = [
        r["account_id"]
        for r in conn.execute(
            "SELECT DISTINCT account_id FROM purchase_plan_lines WHERE plan_id=?",
            (plan["id"],),
        ).fetchall()
    ]
    accounts = [
        _account_payload(conn, _load_account(conn, aid)) for aid in account_ids
    ]
    lines = _line_rows(conn, plan["id"])
    return {
        "id": plan["id"],
        "sheet_id": plan["sheet_id"],
        "base_revision": plan["base_revision"],
        "amount_column": plan["amount_column"],
        "revision": plan["revision"],
        "status": plan["status"],
        "created_at": plan["created_at"],
        "cancelled_at": plan["cancelled_at"],
        "line_count": len(lines),
        "reserved_cents": sum(l["reserved_cents"] for l in lines),
        "committed_cents": conn.execute(
            "SELECT COALESCE(SUM(oi.amount_cents), 0) AS n "
            "FROM purchase_order_items oi "
            "JOIN purchase_orders o ON o.id = oi.order_id "
            "WHERE o.plan_id=?",
            (plan["id"],),
        ).fetchone()["n"],
        "accounts": accounts,
    }


# --------------------------------------------------------------------------
# accounts
# --------------------------------------------------------------------------
def create_account(conn: sqlite3.Connection,
                   req: CreateAccountRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute(
            "SELECT 1 FROM budget_accounts WHERE code=?", (req.code,)
        ).fetchone():
            raise Conflict(f"budget account code {req.code!r} already exists")
        cur = conn.execute(
            "INSERT INTO budget_accounts (code, name, limit_cents) "
            "VALUES (?, ?, ?)",
            (req.code, req.name, req.limit_cents),
        )
        account = _load_account(conn, cur.lastrowid)
        payload = _account_payload(conn, account)
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return payload


def list_accounts(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "SELECT * FROM budget_accounts ORDER BY id"
    ).fetchall()
    return {"accounts": [_account_payload(conn, r) for r in rows]}


def get_account(conn: sqlite3.Connection, account_id: int) -> dict:
    return _account_payload(conn, _load_account(conn, account_id))


# --------------------------------------------------------------------------
# plans: create
# --------------------------------------------------------------------------
def create_plan(conn: sqlite3.Connection, req: CreatePlanRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        sheet = _load_sheet(conn, req.sheet_id)
        if sheet["revision"] != req.base_revision:
            raise RevisionConflict(
                f"base_revision {req.base_revision} is stale; "
                f"current revision is {sheet['revision']}"
            )
        columns = json.loads(sheet["columns_json"])
        if req.amount_column not in columns:
            raise InvalidRequest(
                f"unknown amount column {req.amount_column!r}"
            )
        # Resolve every selected row to its permanent identity first. Row
        # numbers are interpreted on the referenced revision's layout; the
        # revision check above guarantees the layout we read is that revision.
        alive = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM sheet_rows WHERE sheet_id=? AND deleted=0 "
                "ORDER BY position",
                (req.sheet_id,),
            ).fetchall()
        ]
        resolved: list[tuple[int, int, int]] = []
        for line in req.lines:
            if not 1 <= line.row <= len(alive):
                raise InvalidRequest(f"row {line.row} out of range")
            row_id = alive[line.row - 1]
            account = _load_account(conn, line.account_id)
            total = _calculated_total(
                conn, req.sheet_id, row_id, req.amount_column
            )
            if total is None:
                raise InvalidRequest(
                    f"row {line.row} has no positive calculated amount in "
                    f"column {req.amount_column!r}"
                )
            resolved.append((row_id, account["id"], total))

        # Validate the complete plan against the post-reservation balances
        # before inserting anything: accounts are shared between plans.
        deltas: dict[int, int] = {}
        for _row_id, account_id, total in resolved:
            deltas[account_id] = deltas.get(account_id, 0) + total
        for account_id, delta in deltas.items():
            account = _load_account(conn, account_id)
            committed = _committed_by_account(conn, account_id)
            reserved = _reserved_by_account(conn, account_id)
            if committed + reserved + delta > account["limit_cents"]:
                raise BudgetExceeded(
                    f"budget account {account['code']!r} would exceed its "
                    f"limit: committed {committed} + reserved {reserved} + "
                    f"new {delta} > limit {account['limit_cents']} (cents)"
                )

        cur = conn.execute(
            "INSERT INTO purchase_plans "
            "(sheet_id, base_revision, amount_column, revision, status) "
            "VALUES (?, ?, ?, 1, 'active')",
            (req.sheet_id, req.base_revision, req.amount_column),
        )
        plan_id = cur.lastrowid
        for row_id, account_id, total in resolved:
            conn.execute(
                "INSERT INTO purchase_plan_lines "
                "(plan_id, row_id, account_id, quoted_cents, reserved_cents, "
                " quote_revision) VALUES (?, ?, ?, ?, ?, ?)",
                (plan_id, row_id, account_id, total, total,
                 req.base_revision),
            )
        _audit(conn, plan_id, "plan_created", {
            "sheet_id": req.sheet_id,
            "base_revision": req.base_revision,
            "amount_column": req.amount_column,
            "lines": [
                {"row_id": rid, "account_id": aid, "quoted_cents": total}
                for rid, aid, total in resolved
            ],
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return get_plan(conn, plan_id)


def get_plan(conn: sqlite3.Connection, plan_id: int) -> dict:
    plan = _load_plan(conn, plan_id)
    body = _plan_summary(conn, plan)
    positions = _positions(conn, plan["sheet_id"])
    body["lines"] = [
        _line_payload(conn, plan, line, positions)
        for line in _line_rows(conn, plan["id"])
    ]
    body["orders"] = _orders_payload(conn, plan["id"])
    return body


def _line_payload(conn: sqlite3.Connection, plan: sqlite3.Row,
                  line: sqlite3.Row,
                  positions: dict[int, int]) -> dict:
    alive = _row_alive(conn, plan["sheet_id"], line["row_id"])
    orphan = bool(line["orphaned"])
    current = (
        _calculated_total(
            conn, plan["sheet_id"], line["row_id"], plan["amount_column"]
        )
        if alive
        else None
    )
    return {
        "id": line["id"],
        "row_id": line["row_id"],
        "current_row": positions.get(line["row_id"]) if alive else None,
        "row_exists": alive,
        # An orphaned line lost its worksheet row (deleted or replaced after
        # its budget was refreshed away); it is historical only.
        "orphaned": orphan,
        "account_id": line["account_id"],
        "amount_column": plan["amount_column"],
        "quote_revision": line["quote_revision"],
        # The total this line's reservation was last computed from.
        "quoted_total_cents": line["quoted_cents"],
        "current_total_cents": current,
        # A confirmation is allowed only while the row exists and the quote
        # still equals the amount the reservation was based on.
        "quote_current": bool(
            alive and not orphan and current == line["quoted_cents"]
        ),
        "reserved_cents": line["reserved_cents"],
        "ordered_cents": _ordered_by_line(conn, line["id"]),
    }


def _orders_payload(conn: sqlite3.Connection, plan_id: int) -> list[dict]:
    orders = conn.execute(
        "SELECT * FROM purchase_orders WHERE plan_id=? ORDER BY id",
        (plan_id,),
    ).fetchall()
    out = []
    for order in orders:
        items = conn.execute(
            "SELECT * FROM purchase_order_items "
            "WHERE order_id=? ORDER BY id",
            (order["id"],),
        ).fetchall()
        out.append({
            "id": order["id"],
            "request_id": order["request_id"],
            "total_cents": order["total_cents"],
            "created_at": order["created_at"],
            "items": [
                {
                    # Permanent order-detail identifier: later receipts,
                    # invoices and payments reference this id, and it stays
                    # valid after cancellation / reassignment / quote edits.
                    "item_id": item["id"],
                    "line_id": item["line_id"],
                    "row_id": item["row_id"],
                    "account_id": item["account_id"],
                    "amount_cents": item["amount_cents"],
                }
                for item in items
            ],
        })
    return out


# --------------------------------------------------------------------------
# plans: confirm orders
# --------------------------------------------------------------------------
def _normalise_items(items: list[dict]) -> list[dict]:
    """Order-independent canonical form of an order's contents.

    The submitted addressing form is kept (row number vs. permanent row_id),
    so "same content" means the same request body regardless of item order.
    """
    return sorted(
        (
            {
                "row": item["row"],
                "row_id": item["row_id"],
                "amount_cents": item["amount_cents"],
            }
            for item in items
        ),
        key=lambda item: (
            item["row"] or 0,
            item["row_id"] or 0,
            item["amount_cents"],
        ),
    )


def _request_hash(plan_id: int, items: list[dict]) -> str:
    blob = _dump({"plan_id": plan_id, "items": _normalise_items(items)})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _idempotency_key(plan_id: int, request_id: str) -> str:
    return f"{plan_id}:{request_id}"


def _line_lookup(conn: sqlite3.Connection, plan: sqlite3.Row):
    """Return a resolver from a request row reference to a plan line.

    The line-by-identity and line-number-by-identity indexes are built once,
    so resolving a whole request stays linear in the number of plan lines.
    """
    by_row = {line["row_id"]: line for line in _line_rows(conn, plan["id"])}
    number_to_row = {
        pos: rid for rid, pos in _positions(conn, plan["sheet_id"]).items()
    }

    def resolve(ref) -> sqlite3.Row:
        if ref.row_id is not None:
            if ref.row_id not in by_row:
                raise InvalidRequest(
                    f"row_id {ref.row_id} is not part of this plan"
                )
            return by_row[ref.row_id]
        row_id = number_to_row.get(ref.row)
        if row_id is None:
            raise InvalidRequest(f"row {ref.row} does not exist")
        if row_id not in by_row:
            raise InvalidRequest(f"row {ref.row} is not part of this plan")
        return by_row[row_id]

    return resolve


def _check_line_quotable(conn: sqlite3.Connection, plan: sqlite3.Row,
                        line: sqlite3.Row) -> int:
    """Assert the line's original quote is still valid; return its amount.

    The row must still exist with the same permanent identity and its
    calculated amount in the plan's amount column must still equal the total
    the line's reservation was based on. Layout-only moves and edits to
    unrelated quotes leave both intact.
    """
    if line["orphaned"] or not _row_alive(
        conn, plan["sheet_id"], line["row_id"]
    ):
        raise QuoteConflict(
            f"row {line['row_id']} has been removed from the sheet"
        )
    current = _calculated_total(
        conn, plan["sheet_id"], line["row_id"], plan["amount_column"]
    )
    if current is None:
        raise QuoteConflict(
            f"row {line['row_id']} has no valid calculated amount"
        )
    if current != line["quoted_cents"]:
        raise QuoteConflict(
            f"row {line['row_id']} quote changed: reserved against "
            f"{line['quoted_cents']} cents, current is {current}; "
            "refresh the plan first"
        )
    return current


def confirm_orders(conn: sqlite3.Connection, plan_id: int,
                   req: ConfirmOrdersRequest) -> dict:
    """Confirm one or more partial orders for a plan.

    Idempotency is decided first and purely from the stored request body, so
    a replay of the same request_id with the same contents returns the
    original order even after the quote, account or plan state has changed.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _load_plan(conn, plan_id)
        body = {
            "request_id": req.request_id,
            "items": [
                {
                    "row": item.row,
                    "row_id": item.row_id,
                    "amount_cents": item.amount_cents,
                }
                for item in req.items
            ],
        }
        content_hash = _request_hash(plan_id, body["items"])
        existing = conn.execute(
            "SELECT * FROM purchase_orders WHERE plan_id=? AND request_id=?",
            (plan_id, req.request_id),
        ).fetchone()
        if existing is not None:
            if existing["request_hash"] != content_hash:
                raise IdempotencyConflict(
                    f"request_id {req.request_id!r} was already used with "
                    "different order contents"
                )
            order_id = existing["id"]
            conn.execute("COMMIT")
            return _order_payload(conn, order_id)

        plan = _load_plan(conn, plan_id)
        _require_active(plan)
        _check_revision(plan, req.revision)

        # ---- resolve every item to a line before writing anything --------
        resolve = _line_lookup(conn, plan)
        resolved = [(resolve(item), item.amount_cents) for item in req.items]

        # ---- validate every item before writing anything -----------------
        for line, amount in resolved:
            if amount <= 0:
                raise InvalidRequest("order amount must be positive")
            _check_line_quotable(conn, plan, line)
            if amount > line["reserved_cents"]:
                raise Conflict(
                    f"row {line['row_id']} order of {amount} exceeds its "
                    f"remaining reservation {line['reserved_cents']} (cents)"
                )

        total = sum(amount for _line, amount in resolved)
        cur = conn.execute(
            "INSERT INTO purchase_orders "
            "(plan_id, request_id, request_hash, request_json, "
            " plan_revision, total_cents, idempotency_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (plan_id, req.request_id, content_hash, _dump(body),
             plan["revision"], total,
             _idempotency_key(plan_id, req.request_id)),
        )
        order_id = cur.lastrowid
        for line, amount in resolved:
            conn.execute(
                "INSERT INTO purchase_order_items "
                "(order_id, line_id, row_id, account_id, amount_cents) "
                "VALUES (?, ?, ?, ?, ?)",
                (order_id, line["id"], line["row_id"], line["account_id"],
                 amount),
            )
            conn.execute(
                "UPDATE purchase_plan_lines "
                "SET reserved_cents=reserved_cents-? WHERE id=?",
                (amount, line["id"]),
            )
        # Reserved -> committed moves an equal amount, so no account can go
        # over its limit; the check guards against logic regressions.
        for account_id in {line["account_id"] for line, _ in resolved}:
            _ensure_within_limit(conn, account_id)

        conn.execute(
            "UPDATE purchase_plans SET revision=revision+1 WHERE id=?",
            (plan_id,),
        )
        _audit(conn, plan_id, "orders_confirmed", {
            "order_id": order_id,
            "request_id": req.request_id,
            "items": [
                {"line_id": line["id"], "row_id": line["row_id"],
                 "account_id": line["account_id"], "amount_cents": amount}
                for line, amount in resolved
            ],
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return _order_payload(conn, order_id)


def _order_payload(conn: sqlite3.Connection, order_id: int) -> dict:
    order = conn.execute(
        "SELECT * FROM purchase_orders WHERE id=?", (order_id,)
    ).fetchone()
    items = conn.execute(
        "SELECT * FROM purchase_order_items WHERE order_id=? ORDER BY id",
        (order_id,),
    ).fetchall()
    return {
        "id": order["id"],
        "plan_id": order["plan_id"],
        "plan_revision": order["plan_revision"],
        "request_id": order["request_id"],
        "total_cents": order["total_cents"],
        "created_at": order["created_at"],
        "items": [
            {
                "item_id": item["id"],
                "line_id": item["line_id"],
                "row_id": item["row_id"],
                "account_id": item["account_id"],
                "amount_cents": item["amount_cents"],
            }
            for item in items
        ],
    }


# --------------------------------------------------------------------------
# plans: refresh / reassign / cancel
# --------------------------------------------------------------------------
def refresh_plan(conn: sqlite3.Connection, plan_id: int,
                 req: RefreshPlanRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        plan = _load_plan(conn, plan_id)
        _require_active(plan)
        _check_revision(plan, req.revision)
        sheet = _load_sheet(conn, plan["sheet_id"])
        if req.base_revision is not None and req.base_revision != sheet["revision"]:
            raise RevisionConflict(
                f"base_revision {req.base_revision} is stale; "
                f"current revision is {sheet['revision']}"
            )

        max_ordered_by_line = {
            r["line_id"]: r["n"]
            for r in conn.execute(
                "SELECT line_id, SUM(amount_cents) AS n "
                "FROM purchase_order_items GROUP BY line_id"
            ).fetchall()
        }

        changes: list[dict] = []
        new_reservations: dict[int, int] = {}
        for line in _line_rows(conn, plan_id):
            ordered = max_ordered_by_line.get(line["id"], 0)
            if line["orphaned"] or not _row_alive(
                conn, plan["sheet_id"], line["row_id"]
            ):
                # A deleted row releases its unused reservation. A row
                # inserted later has a new identity and never inherits it.
                new_reservations[line["id"]] = (ordered, 0, None)
                changes.append({
                    "line_id": line["id"], "row_id": line["row_id"],
                    "action": "released", "reserved_cents": 0,
                })
                continue
            total = _calculated_total(
                conn, plan["sheet_id"], line["row_id"], plan["amount_column"]
            )
            if total is None:
                raise InvalidRequest(
                    f"row {line['row_id']} no longer has a valid positive "
                    f"amount in column {plan['amount_column']!r}; refresh "
                    "aborted and the plan is unchanged"
                )
            # New reservation: what is still owed on this line. Confirmed
            # spend is untouched and stays on its account.
            remaining = max(total - ordered, 0)
            # The quote baseline stays the full current total (not the
            # reservation), so refreshed rows can be ordered immediately
            # and future confirmations compare against the right amount.
            new_reservations[line["id"]] = (ordered, remaining, total)
            changes.append({
                "line_id": line["id"], "row_id": line["row_id"],
                "action": "updated", "quoted_total_cents": total,
                "ordered_cents": ordered, "reserved_cents": remaining,
            })

        # Every balance check uses the post-change world: reservations
        # released by one line in this refresh may fund another line. Since
        # the only per-account deltas come from this plan, applying its net
        # delta to the current balance is exact.
        per_account: dict[int, int] = {}
        for line in _line_rows(conn, plan_id):
            _ordered, new, _total = new_reservations[line["id"]]
            delta = new - line["reserved_cents"]
            if delta:
                per_account[line["account_id"]] = (
                    per_account.get(line["account_id"], 0) + delta
                )
        failed: list[str] = []
        for account_id, delta in sorted(per_account.items()):
            if delta <= 0:
                continue
            account = _load_account(conn, account_id)
            committed = _committed_by_account(conn, account_id)
            reserved = _reserved_by_account(conn, account_id)
            if committed + reserved + delta > account["limit_cents"]:
                failed.append(
                    f"{account['code']!r}: committed {committed} + reserved "
                    f"{reserved} + increase {delta} > limit "
                    f"{account['limit_cents']}"
                )
        if failed:
            raise BudgetExceeded(
                "refresh would exceed budget: " + "; ".join(failed)
            )

        for line in _line_rows(conn, plan_id):
            ordered, new_reserved, total = new_reservations[line["id"]]
            if not _row_alive(conn, plan["sheet_id"], line["row_id"]):
                # Keep the identity as an orphan (reservation zero) so its
                # order history and account attribution stay queryable.
                conn.execute(
                    "UPDATE purchase_plan_lines SET reserved_cents=0, "
                    "orphaned=1 WHERE id=?",
                    (line["id"],),
                )
                continue
            conn.execute(
                "UPDATE purchase_plan_lines SET reserved_cents=?, "
                "quoted_cents=?, quote_revision=? WHERE id=?",
                (new_reserved, total, sheet["revision"], line["id"]),
            )
        conn.execute(
            "UPDATE purchase_plans SET revision=revision+1, base_revision=? "
            "WHERE id=?",
            (sheet["revision"], plan_id),
        )
        _audit(conn, plan_id, "plan_refreshed", {
            "sheet_revision": sheet["revision"],
            "changes": changes,
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return get_plan(conn, plan_id)


def reassign_lines(conn: sqlite3.Connection, plan_id: int,
                   req: ReassignRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        plan = _load_plan(conn, plan_id)
        _require_active(plan)
        _check_revision(plan, req.revision)
        resolve = _line_lookup(conn, plan)
        targets: list[tuple[sqlite3.Row, int]] = []
        for item in req.lines:
            line = resolve(item)
            _load_account(conn, item.account_id)
            targets.append((line, item.account_id))

        # Account balances after moving each line's remaining reservation.
        deltas: dict[int, int] = {}
        for line, account_id in targets:
            if line["account_id"] == account_id:
                continue
            deltas[line["account_id"]] = (
                deltas.get(line["account_id"], 0) - line["reserved_cents"]
            )
            deltas[account_id] = deltas.get(account_id, 0) + line["reserved_cents"]
        for account_id, delta in deltas.items():
            if delta <= 0:
                continue
            account = _load_account(conn, account_id)
            committed = _committed_by_account(conn, account_id)
            reserved = _reserved_by_account(conn, account_id)
            if committed + reserved + delta > account["limit_cents"]:
                raise BudgetExceeded(
                    f"budget account {account['code']!r} would exceed its "
                    f"limit: committed {committed} + reserved {reserved} + "
                    f"moved {delta} > limit {account['limit_cents']} (cents)"
                )
        for line, account_id in targets:
            if line["account_id"] == account_id:
                continue
            conn.execute(
                "UPDATE purchase_plan_lines SET account_id=? WHERE id=?",
                (account_id, line["id"]),
            )
        conn.execute(
            "UPDATE purchase_plans SET revision=revision+1 WHERE id=?",
            (plan_id,),
        )
        _audit(conn, plan_id, "lines_reassigned", {
            "lines": [
                {"line_id": line["id"], "from": line["account_id"],
                 "to": account_id}
                for line, account_id in targets
            ],
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return get_plan(conn, plan_id)


def cancel_plan(conn: sqlite3.Connection, plan_id: int,
                req: CancelPlanRequest) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        plan = _load_plan(conn, plan_id)
        _require_active(plan)
        _check_revision(plan, req.revision)
        lines = _line_rows(conn, plan_id)
        released = sum(line["reserved_cents"] for line in lines)
        conn.execute(
            "UPDATE purchase_plan_lines SET reserved_cents=0 WHERE plan_id=?",
            (plan_id,),
        )
        conn.execute(
            "UPDATE purchase_plans SET status='cancelled', "
            "cancelled_at=datetime('now'), revision=revision+1 WHERE id=?",
            (plan_id,),
        )
        _audit(conn, plan_id, "plan_cancelled", {
            "released_cents": released,
        })
        conn.execute("COMMIT")
    except Exception:
        conn.rollback()
        raise
    return get_plan(conn, plan_id)


# --------------------------------------------------------------------------
# queries
# --------------------------------------------------------------------------
def list_plans(conn: sqlite3.Connection, sheet_id: int | None = None,
               status: str | None = None) -> dict:
    clauses = []
    params: list = []
    if sheet_id is not None:
        clauses.append("sheet_id=?")
        params.append(sheet_id)
    if status is not None:
        clauses.append("status=?")
        params.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        "SELECT * FROM purchase_plans" + where + " ORDER BY id", params
    ).fetchall()
    return {"plans": [_plan_summary(conn, row) for row in rows]}


def plan_orders(conn: sqlite3.Connection, plan_id: int) -> dict:
    _load_plan(conn, plan_id)
    return {"plan_id": plan_id, "orders": _orders_payload(conn, plan_id)}


def plan_audit(conn: sqlite3.Connection, plan_id: int,
               after_id: int = 0, limit: int = PAGE_SIZE) -> dict:
    _load_plan(conn, plan_id)
    limit = max(1, min(limit, PAGE_SIZE))
    rows = conn.execute(
        "SELECT * FROM purchase_audit WHERE plan_id=? AND id>? "
        "ORDER BY id LIMIT ?",
        (plan_id, after_id, limit),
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
        "plan_id": plan_id,
        "events": events,
        "next_after_id": events[-1]["id"] if events else None,
    }


# --------------------------------------------------------------------------
# restart
# --------------------------------------------------------------------------
# No in-memory counters are kept between requests: every balance is derived
# from the durable line / order tables inside the request's transaction, and
# the audit journal is append-only. A restart simply reopens the same SQLite
# file and continues; ``plan_audit`` exposes the journal for verification.
