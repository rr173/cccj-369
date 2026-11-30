"""Pydantic models for purchasing plans.

All monetary fields are integer cents (never floats).
"""
from __future__ import annotations

from pydantic import Field, field_validator

from .models import MAX_INT, StrictModel


class CreateAccountRequest(StrictModel):
    code: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    limit_cents: int = Field(ge=0, le=MAX_INT)

    @field_validator("code")
    @classmethod
    def _normalise_code(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("code must be non-empty")
        return value


class PlanLineInput(StrictModel):
    row: int = Field(ge=1)
    account_id: int = Field(ge=1)


class CreatePlanRequest(StrictModel):
    sheet_id: int = Field(ge=1)
    base_revision: int = Field(ge=1)
    amount_column: str = Field(min_length=1)
    lines: list[PlanLineInput] = Field(min_length=1)

    @field_validator("lines")
    @classmethod
    def _unique_rows(cls, lines: list[PlanLineInput]) -> list[PlanLineInput]:
        rows = [line.row for line in lines]
        if len(set(rows)) != len(rows):
            raise ValueError("a worksheet row may be selected only once per plan")
        return lines


class _RowRef(StrictModel):
    """A worksheet row referenced either by current line number or by its
    permanent ``row_id`` (returned by the read model as ``current_row`` /
    ``row_id``). Exactly one form must be supplied."""

    row: int | None = Field(default=None, ge=1)
    row_id: int | None = Field(default=None, ge=1)

    @field_validator("row_id")
    @classmethod
    def _one_form(cls, value: int | None, info) -> int | None:
        if (value is None) == (info.data.get("row") is None):
            raise ValueError("supply exactly one of row or row_id")
        return value


class ConfirmItem(_RowRef):
    amount_cents: int = Field(ge=1, le=MAX_INT)


class ConfirmOrdersRequest(StrictModel):
    request_id: str = Field(min_length=1, max_length=200)
    items: list[ConfirmItem] = Field(min_length=1)
    # Optional optimistic token; absent means "no precondition".
    revision: int | None = Field(default=None, ge=1)

    @field_validator("items")
    @classmethod
    def _unique_repeats(cls, items: list[ConfirmItem]) -> list[ConfirmItem]:
        keys = [item.row if item.row is not None else ("id", item.row_id)
                for item in items]
        if len(set(keys)) != len(keys):
            raise ValueError("a row may be ordered only once per request")
        return items


class RefreshPlanRequest(StrictModel):
    # Optional: refresh against a specific sheet revision instead of the
    # current committed one, and optionally require a plan revision.
    base_revision: int | None = Field(default=None, ge=1)
    revision: int | None = Field(default=None, ge=1)


class ReassignLine(_RowRef):
    account_id: int = Field(ge=1)


class ReassignRequest(StrictModel):
    lines: list[ReassignLine] = Field(min_length=1)
    revision: int | None = Field(default=None, ge=1)

    @field_validator("lines")
    @classmethod
    def _unique_rows(cls, lines: list[ReassignLine]) -> list[ReassignLine]:
        keys = [line.row if line.row is not None else ("id", line.row_id)
                for line in lines]
        if len(set(keys)) != len(keys):
            raise ValueError("a row may be reassigned only once per request")
        return lines


class CancelPlanRequest(StrictModel):
    revision: int | None = Field(default=None, ge=1)
