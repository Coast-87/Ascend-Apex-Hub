import logging
import sys
import traceback
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, exc, text

from app import mcp_remote, worker
from app.auth import Principal
from app.db import create_database_engine, get_session
from app.main import app
from app.platform import dashboard, material_policy


def test_database_engine_hides_bound_parameters(monkeypatch):
    monkeypatch.setenv("APEX_DATABASE_URL", "postgresql+psycopg://")
    engine = create_database_engine()
    try:
        assert engine.hide_parameters is True
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "error, status, code",
    [
        (
            exc.IntegrityError(
                "INSERT INTO materials (body) VALUES (:body)",
                {"body": "synthetic-private-bind"},
                Exception("synthetic-private-error\nDETAIL: synthetic-private-row"),
            ),
            500,
            "DATABASE_ERROR",
        ),
        (exc.SQLAlchemyError("synthetic-private-message"), 500, "DATABASE_ERROR"),
        (
            exc.OperationalError(None, None, Exception("synthetic-private-driver")),
            503,
            "SERVICE_UNAVAILABLE",
        ),
        (exc.TimeoutError("synthetic-private-timeout"), 503, "SERVICE_UNAVAILABLE"),
    ],
)
def test_database_errors_are_redacted(monkeypatch, caplog, error, status, code):
    request_id = None

    def fail_session(request: Request):
        nonlocal request_id
        request_id = str(request.state.request_id)
        raise error

    monkeypatch.setitem(app.dependency_overrides, get_session, fail_session)
    caplog.set_level(logging.DEBUG)
    response = TestClient(app).post(
        "/api/v1/auth/login",
        json={"username": "example", "password": "synthetic-private-password"},
    )
    assert response.status_code == status
    body = response.json()
    assert body["code"] == code
    assert body["retryable"] is (status == 503)
    assert body["request_id"] == response.headers["X-Request-ID"] == request_id
    assert "synthetic-private-" not in response.text
    assert "synthetic-private-" not in str(response.headers)
    assert "synthetic-private-" not in caplog.text


def _fail_query(*args, **kwargs):
    raise exc.DataError(
        "SELECT :body",
        {"body": "synthetic-private-bind"},
        Exception("DETAIL: synthetic-private-row"),
    )


def test_mcp_does_not_forward_database_diagnostics(monkeypatch):
    principal = Principal(uuid4(), uuid4(), uuid4(), frozenset({"knowledge:read"}))
    monkeypatch.setattr(material_policy, "authorize", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_remote, "set_team_context", _fail_query)
    token = mcp_remote._mcp_context.set((None, principal))
    try:
        with pytest.raises(mcp_remote.ToolError, match="DATABASE_ERROR") as caught:
            with mcp_remote._scoped_session():
                pytest.fail("The database context must be established first")
        assert "synthetic-private-" not in "".join(
            traceback.format_exception(caught.value)
        )
    finally:
        mcp_remote._mcp_context.reset(token)


def test_mcp_commit_failure_rolls_back_and_hides_diagnostics(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.execute(text("create table changes (id integer primary key)"))
    principal = Principal(uuid4(), uuid4(), uuid4(), frozenset({"proposals:write"}))
    monkeypatch.setattr(material_policy, "authorize", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_remote, "set_team_context", lambda *a: None)
    monkeypatch.setattr(mcp_remote.batches, "select_batch", lambda *a, **kw: principal)
    token = mcp_remote._mcp_context.set((engine, principal))
    try:
        with pytest.raises(mcp_remote.ToolError, match="DATABASE_ERROR") as caught:
            with mcp_remote._scoped_session("proposals:write") as (db, _):
                db.execute(text("insert into changes values (1)"))
                event.listen(db, "before_commit", _fail_query)
        assert "synthetic-private-" not in "".join(
            traceback.format_exception(caught.value)
        )
        with engine.connect() as check:
            assert check.scalar(text("select count(*) from changes")) == 0
    finally:
        mcp_remote._mcp_context.reset(token)
        engine.dispose()


def test_background_failures_log_only_the_error_class(monkeypatch, caplog):
    monkeypatch.setattr(sys, "argv", ["worker", "--once"])
    monkeypatch.setattr(worker, "process_one", _fail_query)
    monkeypatch.setattr(dashboard, "maintenance", _fail_query)
    worker.main()
    assert "Knowledge checks failed (DataError)" in caplog.text
    assert "Team status update failed (DataError)" in caplog.text
    assert "synthetic-private-" not in caplog.text
