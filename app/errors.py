"""Domain errors mapped to HTTP responses in main.py."""
from __future__ import annotations


class SheetError(Exception):
    """Base class for expected, client-facing failures."""

    status_code = 400


class NotFound(SheetError):
    status_code = 404


class Conflict(SheetError):
    """The request conflicts with the resource's current state."""

    status_code = 409


class RevisionConflict(Conflict):
    """The supplied base_revision is older than the current one."""


class BudgetExceeded(Conflict):
    """A plan needs more budget than a budget account still has available."""


class PlanStateConflict(Conflict):
    """The operation is not valid for the plan's current status."""


class QuoteConflict(Conflict):
    """A quoted row's current sheet value no longer matches the reservation."""


class IdempotencyConflict(Conflict):
    """A request_id was reused with different order contents."""


class InvalidBatch(SheetError):
    """An edit's coordinates or input are illegal; the whole batch is dropped."""

    status_code = 422


class InvalidRequest(SheetError):
    """A purchasing request is semantically invalid."""

    status_code = 422


class MergeConflict(Conflict):
    """A draft cannot be published; carries structured conflict details."""

    def __init__(self, message: str, payload: dict | None = None) -> None:
        super().__init__(message)
        self.payload = payload or {}
