"""Pydantic models for quotation drafts."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

from .models import StrictModel


class CreateDraftRequest(StrictModel):
    # The draft is created from this revision; it must be the official
    # sheet's current revision. Omitted -> the current revision.
    base_revision: int | None = Field(default=None, ge=1)


class DraftResolution(StrictModel):
    """A reviewer's choice for one cell both sides changed differently."""

    row_id: int = Field(ge=1)
    column: str = Field(min_length=1)
    choice: Literal["official", "draft"]


class PublishDraftRequest(StrictModel):
    # Must match the official and draft revisions the reviewer previewed.
    base_revision: int = Field(ge=1)
    draft_revision: int = Field(ge=1)
    resolutions: list[DraftResolution] = Field(default_factory=list)

    @field_validator("resolutions")
    @classmethod
    def _unique_cells(cls, resolutions: list[DraftResolution]) -> list:
        keys = [(r.row_id, r.column) for r in resolutions]
        if len(set(keys)) != len(keys):
            raise ValueError("a cell may be resolved only once")
        return resolutions
