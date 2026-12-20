"""Pure contract tests for command-center scope and transition invariants."""

from __future__ import annotations

import pytest

from app.errors import ApiError
from app.platform import command_center


def test_strict_single_op_scope_rejects_cross_op_task() -> None:
    with pytest.raises(ApiError) as exc_info:
        command_center._scope_guard(
            op_slug="01-concatd",
            focus_op_slug="03-ctclossv2",
            scope_policy="STRICT_OP",
        )
    assert exc_info.value.code == "COMMAND_SCOPE_VIOLATION"


def test_global_scope_allows_cross_op_context() -> None:
    command_center._scope_guard(
        op_slug="01-concatd",
        focus_op_slug=None,
        scope_policy="GLOBAL",
    )


def test_create_task_requires_explicit_op_scope() -> None:
    with pytest.raises(ApiError) as exc_info:
        command_center.create_task(
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            op_slug="",
            task_kind="probe",
            title="missing scope",
        )
    assert exc_info.value.code == "INVALID_TASK_SCOPE"


def test_task_status_contract_contains_verification_and_failure_paths() -> None:
    assert "waiting_evidence" in command_center.TASK_STATUSES
    assert "verified" in command_center.TASK_STATUSES
    assert "failed" in command_center.TASK_STATUSES
    assert "verified" in command_center._TRANSITIONS["waiting_evidence"]
    assert "failed" in command_center._TRANSITIONS["waiting_evidence"]


def test_acknowledged_task_can_report_waiting_evidence() -> None:
    assert "waiting_evidence" in command_center._TRANSITIONS["acknowledged"]
