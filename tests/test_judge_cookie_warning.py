"""Unit tests for judge cookie expiry warning cooldown."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from app.platform import judge


def test_cookie_expiry_warning_suppresses_recent_duplicate(monkeypatch) -> None:
    now = datetime(2026, 12, 20, 16, 0, 0, tzinfo=UTC)
    submitter = SimpleNamespace(
        id=uuid4(),
        kind="main",
        label="synthetic-main",
        cookie_expires_at=now + timedelta(hours=24),
    )
    emitted: list[dict] = []
    monkeypatch.setattr(
        judge, "emit_activity", lambda *args, **kwargs: emitted.append(kwargs)
    )

    class _Session:
        def __init__(self, existing_id):
            self._existing_id = existing_id

        def scalar(self, _stmt):
            return self._existing_id

    assert (
        judge._check_cookie_expiry_warning(_Session(None), uuid4(), submitter, now=now)
        is True
    )
    assert len(emitted) == 1

    assert (
        judge._check_cookie_expiry_warning(
            _Session(uuid4()), uuid4(), submitter, now=now
        )
        is False
    )
    assert len(emitted) == 1
