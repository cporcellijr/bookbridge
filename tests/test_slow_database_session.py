"""A database session that stalls names the function that held it."""

import logging
import time

from sqlalchemy import text

from src.db import database_service as database_service_module
from src.db.database_service import DatabaseService


def _hold_session(service: DatabaseService, seconds: float) -> None:
    with service.get_session() as session:
        session.execute(text("SELECT 1"))
        time.sleep(seconds)


def test_only_a_slow_session_is_logged_with_its_caller(tmp_path, monkeypatch, caplog):
    service = DatabaseService(str(tmp_path / "database.db"))
    monkeypatch.setattr(database_service_module, "SLOW_SESSION_SECONDS", 0.5)
    caplog.set_level(logging.INFO, logger=database_service_module.__name__)

    _hold_session(service, 0)
    assert "Slow database session" not in caplog.text

    _hold_session(service, 0.6)
    assert "🐢 Slow database session: 0." in caplog.text
    assert "in _hold_session (commit 0.0s, thread MainThread)" in caplog.text
