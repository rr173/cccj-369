"""Pytest fixtures: every test gets an isolated SQLite file."""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test_quote.db"
    monkeypatch.setenv("QUOTE_DB_PATH", str(db_path))
    # Import after the env var is set so config picks the test database.
    from app import config, db, main

    importlib.reload(config)
    importlib.reload(db)
    importlib.reload(main)
    db.init_db(str(db_path))
    with TestClient(main.app) as test_client:
        yield test_client
