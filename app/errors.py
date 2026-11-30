"""Domain errors mapped to HTTP responses in main.py."""
from __future__ import annotations


class SheetError(Exception):
    """Base class for expected, client-facing failures."""

    status_code = 400


class NotFound(SheetError):
    status_code = 404


class RevisionConflict(SheetError):
    """The supplied base_revision is older than the current one."""

    status_code = 409


class InvalidBatch(SheetError):
    """An edit's coordinates or input are illegal; the whole batch is dropped."""

    status_code = 422
