"""Pydantic models for the HTTP API.

Formula wire format (chosen for this service)::

    {"terms": [
        {"type": "integer", "value": 5},
        {"type": "cell", "column": "price", "row": 3},
        {"type": "sum", "column": "price", "from_row": 2, "to_row": 6}
    ]}

All row numbers in a request refer to the layout visible after the preceding
steps of the same batch have been applied.
"""
from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Signed 64-bit range; SQLite stores integers natively in this range.
MIN_INT = -(2**63)
MAX_INT = 2**63 - 1


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IntegerTerm(StrictModel):
    type: Literal["integer"]
    value: int = Field(ge=MIN_INT, le=MAX_INT)


class CellTerm(StrictModel):
    type: Literal["cell"]
    column: str = Field(min_length=1)
    row: int = Field(ge=1)


class SumTerm(StrictModel):
    type: Literal["sum"]
    column: str = Field(min_length=1)
    from_row: int = Field(ge=1)
    to_row: int = Field(ge=1)


FormulaTerm = Annotated[
    Union[IntegerTerm, CellTerm, SumTerm],
    Field(discriminator="type"),
]


class FormulaInput(StrictModel):
    terms: list[FormulaTerm] = Field(min_length=1)

    @field_validator("terms")
    @classmethod
    def _check_sum_order(cls, terms: list) -> list:
        for term in terms:
            if isinstance(term, SumTerm) and term.from_row > term.to_row:
                raise ValueError("sum from_row must be <= to_row")
        return terms


class CreateSheetRequest(StrictModel):
    columns: list[str] = Field(min_length=1)
    blank_rows: int = Field(default=0, ge=0)

    @field_validator("columns")
    @classmethod
    def _check_columns(cls, columns: list[str]) -> list[str]:
        if any(not c.strip() for c in columns):
            raise ValueError("column names must be non-empty")
        if len(set(columns)) != len(columns):
            raise ValueError("column names must be unique")
        return columns


class InsertRowsOp(StrictModel):
    op: Literal["insert_rows"]
    position: int = Field(ge=1)
    count: int = Field(ge=1)


class DeleteRowsOp(StrictModel):
    op: Literal["delete_rows"]
    from_row: int = Field(ge=1)
    to_row: int = Field(ge=1)


class MoveRowsOp(StrictModel):
    op: Literal["move_rows"]
    from_row: int = Field(ge=1)
    to_row: int = Field(ge=1)
    position: int = Field(ge=1)


class SetIntegerOp(StrictModel):
    op: Literal["set_integer"]
    row: int = Field(ge=1)
    column: str = Field(min_length=1)
    value: int = Field(ge=MIN_INT, le=MAX_INT)


class ClearCellOp(StrictModel):
    op: Literal["clear_cell"]
    row: int = Field(ge=1)
    column: str = Field(min_length=1)


class SetFormulaOp(StrictModel):
    op: Literal["set_formula"]
    row: int = Field(ge=1)
    column: str = Field(min_length=1)
    formula: FormulaInput


BatchOp = Annotated[
    Union[
        InsertRowsOp,
        DeleteRowsOp,
        MoveRowsOp,
        SetIntegerOp,
        ClearCellOp,
        SetFormulaOp,
    ],
    Field(discriminator="op"),
]


class BatchRequest(StrictModel):
    base_revision: int = Field(ge=1)
    edits: list[BatchOp] = Field(min_length=1)


class ReadCellsRequest(StrictModel):
    column: str | None = None
    from_row: int = Field(default=1, ge=1)
    to_row: int = Field(ge=1)

    @field_validator("to_row")
    @classmethod
    def _check_order(cls, value: int, info) -> int:
        start = info.data.get("from_row", 1)
        if value < start:
            raise ValueError("to_row must be >= from_row")
        return value
