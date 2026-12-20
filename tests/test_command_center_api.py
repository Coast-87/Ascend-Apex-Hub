"""Pure API contract tests for Command Center scope safety."""

from __future__ import annotations

import pytest

from app.api.command_center_routes import _enforce_scope
from app.errors import ApiError


def test_strict_scope_accepts_matching_op() -> None:
    _enforce_scope(
        requested_op_slug="03-ctclossv2",
        op_slug="03-ctclossv2",
        scope_policy="STRICT_OP",
    )


def test_strict_scope_rejects_cross_op_task() -> None:
    with pytest.raises(ApiError) as exc_info:
        _enforce_scope(
            requested_op_slug="03-ctclossv2",
            op_slug="01-concatd",
            scope_policy="STRICT_OP",
        )
    assert exc_info.value.code == "COMMAND_SCOPE_VIOLATION"


def test_op_request_cannot_use_global_policy() -> None:
    with pytest.raises(ApiError) as exc_info:
        _enforce_scope(
            requested_op_slug="03-ctclossv2",
            op_slug="03-ctclossv2",
            scope_policy="GLOBAL",
        )
    assert exc_info.value.code == "INVALID_SCOPE_POLICY"


def test_global_request_allows_no_target() -> None:
    _enforce_scope(requested_op_slug=None, op_slug=None, scope_policy="GLOBAL")


def test_locked_thread_rejects_mismatched_message_focus() -> None:
    with pytest.raises(ApiError) as exc_info:
        _enforce_scope(
            requested_op_slug="03-ctclossv2",
            op_slug="01-concatd",
            scope_policy="STRICT_OP",
        )
    assert exc_info.value.code == "COMMAND_SCOPE_VIOLATION"
