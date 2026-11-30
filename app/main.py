"""HTTP layer. Only JSON APIs are exposed - no pages, no Excel handling."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import purchasing, service
from .db import connect, init_db, write_lock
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
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": type(exc).__name__, "detail": str(exc)},
    )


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
        "SELECT columns_json FROM sheets WHERE id=?", (sheet_id,)
    ).fetchone()
    if row is None:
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


@app.get("/health")
def health():
    return {"status": "ok"}
