"""HTTP layer. Only JSON APIs are exposed - no pages, no Excel handling."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import drafts, purchasing, service, settlement
from .db import connect, init_db, write_lock
from .draft_models import CreateDraftRequest, PublishDraftRequest
from .errors import InvalidBatch, NotFound, SheetError
from .models import (
    BatchRequest,
    CreateSheetRequest,
    ReadCellsRequest,
)
from .purchasing_models import (
    CancelPlanRequest,
    ConfirmOrdersRequest,
    CreateAccountRequest,
    CreatePlanRequest,
    ReassignRequest,
    RefreshPlanRequest,
)
from .settlement_models import (
    ApproveInvoiceRequest,
    CreateReceiptRequest,
    CreateReturnRequest,
    PayInvoiceRequest,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Quotation Sheet Service",
    version="1.0.0",
    description=(
        "Shared quotation worksheet backend with identity-based formula "
        "references, layout edits and transactional batches."
    ),
    lifespan=lifespan,
)


@app.exception_handler(SheetError)
async def _sheet_error_handler(request: Request, exc: SheetError) -> JSONResponse:
    content = {"error": type(exc).__name__, "detail": str(exc)}
    payload = getattr(exc, "payload", None)
    if payload:
        # Structured merge conflicts list the exact cells / gaps involved.
        content["conflict"] = jsonable_encoder(payload)
    return JSONResponse(status_code=exc.status_code, content=content)


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": "InvalidBatch",
            "detail": jsonable_encoder(exc.errors()),
        },
    )


def get_columns(conn, sheet_id: int) -> list[str]:
    row = conn.execute(
        "SELECT columns_json, kind FROM sheets WHERE id=?", (sheet_id,)
    ).fetchone()
    if row is None or row["kind"] != "official":
        raise NotFound(f"sheet {sheet_id} not found")
    return json.loads(row["columns_json"])


@app.post("/sheets", status_code=201)
def create_sheet(req: CreateSheetRequest):
    conn = connect()
    try:
        with write_lock():
            conn.execute("BEGIN IMMEDIATE")
            try:
                info = service.create_sheet(conn, req)
                conn.execute("COMMIT")
            except Exception:
                conn.rollback()
                raise
        return info
    finally:
        conn.close()


@app.get("/sheets/{sheet_id}")
def sheet_info(sheet_id: int):
    conn = connect()
    try:
        return service.get_sheet_info(conn, sheet_id)
    finally:
        conn.close()


@app.post("/sheets/{sheet_id}/batch")
def batch_edit(sheet_id: int, req: BatchRequest):
    conn = connect()
    try:
        # Serialise writers; SQLite's own writer lock is the durable
        # guarantee, this lock keeps revision-conflict messaging stable.
        with write_lock():
            return service.apply_batch(conn, sheet_id, req)
    finally:
        conn.close()


@app.get("/sheets/{sheet_id}/cells")
def read_cells(
    sheet_id: int,
    column: str | None = None,
    from_row: int = 1,
    to_row: int = 1,
):
    if to_row < from_row:
        raise InvalidBatch("to_row must be >= from_row")
    conn = connect()
    try:
        columns = get_columns(conn, sheet_id)
        return service.read_cells(
            conn, sheet_id, column, from_row, to_row, columns
        )
    finally:
        conn.close()


@app.post("/sheets/{sheet_id}/cells/query")
def read_cells_post(sheet_id: int, req: ReadCellsRequest):
    conn = connect()
    try:
        columns = get_columns(conn, sheet_id)
        return service.read_cells(
            conn, sheet_id, req.column, req.from_row, req.to_row, columns
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------
# purchasing: writes are serialised with the same write lock as sheet batches
# --------------------------------------------------------------------------
def _mutate(fn, *args):
    conn = connect()
    try:
        with write_lock():
            return fn(conn, *args)
    finally:
        conn.close()


def _read(fn, *args):
    # A read transaction gives every response one consistent snapshot even
    # when plan writes commit concurrently.
    conn = connect()
    try:
        conn.execute("BEGIN")
        try:
            return fn(conn, *args)
        finally:
            conn.rollback()
    finally:
        conn.close()


@app.post("/budget-accounts", status_code=201)
def create_budget_account(req: CreateAccountRequest):
    return _mutate(purchasing.create_account, req)


@app.get("/budget-accounts")
def list_budget_accounts():
    return _read(purchasing.list_accounts)


@app.get("/budget-accounts/{account_id}")
def get_budget_account(account_id: int):
    return _read(purchasing.get_account, account_id)


@app.post("/purchase-plans", status_code=201)
def create_purchase_plan(req: CreatePlanRequest):
    return _mutate(purchasing.create_plan, req)


@app.get("/purchase-plans")
def list_purchase_plans(sheet_id: int | None = None,
                        status: str | None = None):
    return _read(purchasing.list_plans, sheet_id, status)


@app.get("/purchase-plans/{plan_id}")
def get_purchase_plan(plan_id: int):
    return _read(purchasing.get_plan, plan_id)


@app.get("/purchase-plans/{plan_id}/orders")
def get_plan_orders(plan_id: int):
    return _read(purchasing.plan_orders, plan_id)


@app.get("/purchase-plans/{plan_id}/audit")
def get_plan_audit(plan_id: int, after_id: int = 0, limit: int = 500):
    return _read(purchasing.plan_audit, plan_id, after_id, limit)


@app.post("/purchase-plans/{plan_id}/orders")
def confirm_purchase_orders(plan_id: int, req: ConfirmOrdersRequest):
    return _mutate(purchasing.confirm_orders, plan_id, req)


@app.post("/purchase-plans/{plan_id}/refresh")
def refresh_purchase_plan(plan_id: int, req: RefreshPlanRequest):
    return _mutate(purchasing.refresh_plan, plan_id, req)


@app.post("/purchase-plans/{plan_id}/reassign")
def reassign_purchase_lines(plan_id: int, req: ReassignRequest):
    return _mutate(purchasing.reassign_lines, plan_id, req)


@app.post("/purchase-plans/{plan_id}/cancel")
def cancel_purchase_plan(plan_id: int, req: CancelPlanRequest | None = None):
    return _mutate(purchasing.cancel_plan, plan_id,
                   req or CancelPlanRequest())


# --------------------------------------------------------------------------
# quotation drafts: private editable copies, merge preview and publish
# --------------------------------------------------------------------------
@app.post("/sheets/{sheet_id}/drafts", status_code=201)
def create_quote_draft(sheet_id: int, req: CreateDraftRequest | None = None):
    return _mutate(drafts.create_draft, sheet_id,
                   req or CreateDraftRequest())


@app.get("/drafts")
def list_quote_drafts(sheet_id: int | None = None,
                      status: str | None = None):
    return _read(drafts.list_drafts, sheet_id, status)


@app.get("/drafts/{draft_id}")
def get_quote_draft(draft_id: int):
    return _read(drafts.get_draft, draft_id)


@app.get("/drafts/{draft_id}/layout")
def get_draft_layout(draft_id: int):
    return _read(drafts.draft_layout, draft_id)


@app.post("/drafts/{draft_id}/batch")
def draft_batch_edit(draft_id: int, req: BatchRequest):
    return _mutate(drafts.apply_draft_batch, draft_id, req)


@app.get("/drafts/{draft_id}/cells")
def read_draft_cells(draft_id: int, column: str | None = None,
                     from_row: int = 1, to_row: int = 1):
    if to_row < from_row:
        raise InvalidBatch("to_row must be >= from_row")
    return _read(drafts.read_draft_cells, draft_id, column, from_row, to_row)


@app.post("/drafts/{draft_id}/cells/query")
def read_draft_cells_post(draft_id: int, req: ReadCellsRequest):
    return _read(drafts.read_draft_cells, draft_id, req.column,
                 req.from_row, req.to_row)


@app.get("/drafts/{draft_id}/preview")
def preview_quote_draft(draft_id: int):
    return _read(drafts.preview_draft, draft_id)


@app.post("/drafts/{draft_id}/publish")
def publish_quote_draft(draft_id: int, req: PublishDraftRequest):
    return _mutate(drafts.publish_draft, draft_id, req)


@app.get("/drafts/{draft_id}/published")
def published_quote_draft(draft_id: int):
    return _read(drafts.published_payload, draft_id)


# --------------------------------------------------------------------------
# receipts, returns, invoices and payments (warehouse / finance)
#
# These share the same write lock and BEGIN IMMEDIATE discipline as the
# worksheet and purchasing endpoints, so concurrent warehouse and finance
# operations observe some serial order. Every document is scoped to one
# confirmed purchase order; references outside it are rejected.
# --------------------------------------------------------------------------
@app.get("/purchase-orders/{order_id}")
def get_confirmed_order(order_id: int):
    return _read(settlement.get_order, order_id)


@app.get("/purchase-orders/{order_id}/audit")
def get_settlement_audit(order_id: int, after_id: int = 0,
                         limit: int = 500):
    return _read(settlement.settlement_audit, order_id, after_id, limit)


@app.post("/purchase-orders/{order_id}/receipts", status_code=201)
def create_receipt(order_id: int, req: CreateReceiptRequest):
    return _mutate(settlement.create_receipt, order_id, req)


@app.get("/purchase-orders/{order_id}/receipts")
def list_receipts(order_id: int):
    return _read(settlement.list_receipts, order_id)


@app.post("/purchase-orders/{order_id}/receipts/{receipt_id}/returns",
          status_code=201)
def create_return(order_id: int, receipt_id: int,
                  req: CreateReturnRequest):
    return _mutate(settlement.register_return, order_id, receipt_id, req)


@app.post("/purchase-orders/{order_id}/invoices", status_code=201)
def approve_invoice(order_id: int, req: ApproveInvoiceRequest):
    return _mutate(settlement.approve_invoice, order_id, req)


@app.get("/purchase-orders/{order_id}/invoices")
def list_invoices(order_id: int):
    return _read(settlement.list_invoices, order_id)


@app.get("/purchase-orders/{order_id}/receipts/{receipt_id}")
def get_receipt(order_id: int, receipt_id: int):
    return _read(settlement.get_receipt, order_id, receipt_id)


@app.get("/purchase-orders/{order_id}/invoices/{invoice_id}")
def get_invoice(order_id: int, invoice_id: int):
    return _read(settlement.get_invoice, order_id, invoice_id)


@app.post("/purchase-orders/{order_id}/invoices/{invoice_id}/void")
def void_invoice(order_id: int, invoice_id: int):
    return _mutate(settlement.void_invoice, order_id, invoice_id)


@app.post("/purchase-orders/{order_id}/invoices/{invoice_id}/payments")
def pay_invoice(order_id: int, invoice_id: int, req: PayInvoiceRequest):
    return _mutate(settlement.pay_invoice, order_id, invoice_id, req)


@app.get("/health")
def health():
    return {"status": "ok"}
