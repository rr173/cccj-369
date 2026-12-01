"""Pydantic models for receipts, returns, invoices and payments.

All monetary fields are integer cents. Receipts and returns carry strictly
positive amounts; direction is expressed by the endpoint, never by a sign.
"""
from __future__ import annotations

from pydantic import Field, field_validator

from .models import MAX_INT, StrictModel


def _clean_number(value: str | None) -> str | None:
    if value is None:
        return None
    if not value.strip():
        raise ValueError("document number must be non-empty")
    return value


class CreateReceiptRequest(StrictModel):
    # One acceptance receipt for one confirmed order detail.
    item_id: int = Field(ge=1)
    amount_cents: int = Field(ge=1, le=MAX_INT)
    # Optional warehouse document number, unique per order.
    receipt_no: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("receipt_no")
    @classmethod
    def _trim(cls, value: str | None) -> str | None:
        return _clean_number(value)


class CreateReturnRequest(StrictModel):
    # A return from the receipt named in the path. Always positive; the
    # service stores it as a negative movement of that receipt.
    amount_cents: int = Field(ge=1, le=MAX_INT)
    return_no: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("return_no")
    @classmethod
    def _trim(cls, value: str | None) -> str | None:
        return _clean_number(value)


class InvoiceLineInput(StrictModel):
    item_id: int = Field(ge=1)
    amount_cents: int = Field(ge=1, le=MAX_INT)
    # Receipts offered as evidence for this line. Every receipt must belong
    # to this order detail; the amount may be split across several of them.
    receipt_ids: list[int] = Field(min_length=1)

    @field_validator("receipt_ids")
    @classmethod
    def _unique(cls, ids: list[int]) -> list[int]:
        if len(set(ids)) != len(ids):
            raise ValueError("receipt_ids must be unique within a line")
        return ids


class ApproveInvoiceRequest(StrictModel):
    invoice_no: str = Field(min_length=1, max_length=200)
    lines: list[InvoiceLineInput] = Field(min_length=1)

    @field_validator("invoice_no")
    @classmethod
    def _trim(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("invoice_no must be non-empty")
        return value

    @field_validator("lines")
    @classmethod
    def _distinct_items(cls, lines: list[InvoiceLineInput]) -> list[InvoiceLineInput]:
        items = [line.item_id for line in lines]
        if len(set(items)) != len(items):
            raise ValueError("each invoice line must name a different order item")
        return lines


class PayInvoiceRequest(StrictModel):
    # Idempotency token for registering this (whole) payment.
    request_id: str = Field(min_length=1, max_length=200)
