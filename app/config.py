"""Runtime configuration.

The database path can be overridden with the QUOTE_DB_PATH environment
variable so tests can point the service at an isolated file.
"""
from __future__ import annotations

import os

DEFAULT_DB_PATH = os.path.join(os.getcwd(), "quote_sheet.db")
DB_PATH = os.environ.get("QUOTE_DB_PATH", DEFAULT_DB_PATH)
