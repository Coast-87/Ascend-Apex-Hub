"""Command Center scope and task lifecycle contracts."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.admin import create_private_space
from app.errors import ApiError
from app.platform import command_center, commander
from app.platform.models import CommandCenterMessage, CommandCenterTask, ProbeRecord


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


def test_report_task_result_preserves_generation_linkage(monkeypatch) -> None:
    legacy_directive_id = str(uuid4())
    task = SimpleNamespace(
        id=uuid4(),
        space_id=uuid4(),
        op_slug="03-ctclossv2",
        target_agent_id="",
        status="acknowledged",
        result_json={"legacy_directive_id": legacy_directive_id},
    )

    class _Session:
        def flush(self):
            return None

    def fake_transition(_session, row, target, **_kwargs):
        row.status = target

    monkeypatch.setattr(command_center, "_load_task", lambda *_args, **_kwargs: task)
    monkeypatch.setattr(command_center, "_transition_task", fake_transition)
    monkeypatch.setattr(command_center, "_set_presence", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        command_center,
        "_serialize_task",
        lambda row: {"result": dict(row.result_json)},
    )

    result = command_center.report_task_result(
        _Session(),
        task.space_id,
        task.id,
        result={"probe_id": str(uuid4()), "legacy_directive_id": str(uuid4())},
        status="waiting_evidence",
        agent_id="probe-agent",
        op_slug=task.op_slug,
        summary="探针已预约",
    )

    assert result["result"]["legacy_directive_id"] == legacy_directive_id
    assert result["result"]["probe_id"]


def test_ack_rejects_unapproved_work(monkeypatch) -> None:
    task = SimpleNamespace(
        op_slug="synthetic-a",
        target_agent_id="",
        status="queued",
        approval_status="pending",
    )
    monkeypatch.setattr(command_center, "_load_task", lambda *_args, **_kwargs: task)
    with pytest.raises(ApiError) as error:
        command_center.ack_task(None, uuid4(), uuid4(), agent_id="agent")
    assert error.value.code == "TASK_NOT_ACKNOWLEDGEABLE"


@pytest.fixture
def command_db():
    url = os.getenv("APEX_TEST_DB_URL")
    if not url:
        pytest.skip("需要已迁移的隔离 PostgreSQL 实例")
    engine = create_engine(url)
    try:
        with Session(engine) as session:
            suffix = uuid4().hex
            space, _ = create_private_space(
                session, f"space-{suffix}", f"team-{suffix}"
            )
            yield session, space
    finally:
        engine.dispose()


def test_mirrored_directive_review_is_bidirectional(command_db) -> None:
    session, space = command_db

    def make_pair(op_slug="synthetic-a"):
        directive = commander.create_directive(
            session,
            space,
            op_slug="synthetic-a",
            directive_kind="REQUEST_PROBE",
            title="合成探针",
            source="ai_commander",
            status="pending_approval",
            criteria={"command_center_message_id": str(uuid4())},
        )
        task = command_center.create_task(
            session,
            space,
            op_slug=op_slug,
            task_kind="REQUEST_PROBE",
            title="合成探针",
            status="proposed",
            approval_status="pending",
        )
        task_id = UUID(task["id"])
        session.get(CommandCenterTask, task_id).result_json = {
            "legacy_directive_id": directive["id"]
        }
        session.flush()
        return task_id, UUID(directive["id"])

    task_id, directive_id = make_pair()
    approved = commander.update_directive_status(
        session, space, directive_id, action="approve"
    )
    assert approved["status"] == "active"
    assert command_center.get_task(session, space, task_id)["status"] == "queued"
    commander.update_directive_status(session, space, directive_id, action="revoke")
    assert command_center.get_task(session, space, task_id)["status"] == "cancelled"
    with pytest.raises(ApiError):
        command_center.ack_task(session, space, task_id, agent_id="agent")

    task_id, directive_id = make_pair()
    assert (
        command_center.review_task(session, space, task_id, approved=False)["status"]
        == "cancelled"
    )
    assert session.get(commander.CommanderDirective, directive_id).status == "rejected"

    task_id, directive_id = make_pair(op_slug="synthetic-b")
    with pytest.raises(ApiError) as error:
        command_center.review_task(session, space, task_id, approved=True)
    assert error.value.code == "INVALID_LEGACY_DIRECTIVE_LINK"
    assert (
        session.get(commander.CommanderDirective, directive_id).status
        == "pending_approval"
    )


def test_verify_requires_linked_same_problem_measurement(command_db) -> None:
    session, space = command_db
    op = "synthetic-a"
    task_id = UUID(
        command_center.create_task(
            session, space, op_slug=op, task_kind="probe", title="合成探针"
        )["id"]
    )
    command_center.ack_task(session, space, task_id, agent_id="probe-agent")
    probe = ProbeRecord(
        space_id=space,
        op_slug="synthetic-b",
        target_signature="test",
        status="completed",
        score=30,
    )
    session.add(probe)
    session.flush()
    refs = [str(probe.id)]
    command_center.report_task_result(
        session,
        space,
        task_id,
        agent_id="probe-agent",
        result={"probe_id": str(probe.id)},
        evidence_refs=refs,
    )
    with pytest.raises(ApiError) as error:
        command_center.verify_task(session, space, task_id, passed=True)
    assert error.value.code == "TASK_EVIDENCE_REQUIRED"
    with pytest.raises(ApiError) as error:
        command_center.verify_task(
            session, space, task_id, passed=True, evidence_refs=refs
        )
    assert error.value.code == "INVALID_TASK_EVIDENCE"

    # A completion flag by itself is insufficient even when the scope matches.
    probe.op_slug = op
    probe.score = None
    probe.vis_times_json = ["missing"]
    with pytest.raises(ApiError) as error:
        command_center.verify_task(
            session, space, task_id, passed=True, evidence_refs=refs
        )
    assert error.value.code == "INVALID_TASK_EVIDENCE"
    probe.score = 0
    checked = command_center.verify_task(
        session, space, task_id, passed=True, evidence_refs=refs
    )
    assert checked["status"] == "verified"
    assert checked["verification"]["evidence_refs"] == refs


def test_recent_messages_and_scoped_timeline(command_db) -> None:
    session, space = command_db
    thread = command_center.create_thread(session, space, title="合成对话")
    thread_id = UUID(thread["id"])
    now = datetime.now(UTC) - timedelta(minutes=10)
    session.add_all(
        [
            CommandCenterMessage(
                thread_id=thread_id,
                space_id=space,
                role="assistant",
                intent="commander_answer",
                content=f"判断 {index}",
                processing_status="completed",
                created_at=now + timedelta(seconds=index),
            )
            for index in range(201)
        ]
    )
    command_center.ingest_report(
        session,
        space,
        source_role="supervisor",
        summary="监督心跳",
        op_slug="synthetic-a",
    )
    messages = command_center.get_thread(session, space, thread_id)["messages"]
    assert len(messages) == 200
    assert messages[0]["content"] == "判断 1"
    assert messages[-1]["content"] == "判断 200"
    assert command_center.get_global_snapshot(session, space)["decision"] == "判断 200"
    assert command_center.get_op_snapshot(session, space, "synthetic-a")["events"]
    assert not command_center.get_op_snapshot(session, space, "synthetic-b")["events"]


def _presence_row(
    *,
    status: str,
    heartbeat_age: timedelta | None = timedelta(minutes=1),
    current_task_id: UUID | None = None,
    now: datetime | None = None,
) -> SimpleNamespace:
    current = now or datetime(2026, 12, 20, 16, 0, 0, tzinfo=UTC)
    return SimpleNamespace(
        id=uuid4(),
        agent_id="supervisor-synthetic-a",
        role="supervisor",
        op_slug="synthetic-a",
        status=status,
        current_task_id=current_task_id,
        last_heartbeat_at=(None if heartbeat_age is None else current - heartbeat_age),
        last_report="",
        blocked_reason="",
        metadata_json={},
        updated_at=current,
    )


def test_serialize_presence_distinguishes_observing_working_and_stale() -> None:
    now = datetime(2026, 12, 20, 16, 0, 0, tzinfo=UTC)

    observing = command_center._serialize_presence(
        _presence_row(status="observing", now=now), now=now
    )
    assert observing["status"] == "observing"
    assert observing["is_stale"] is False
    assert observing["is_working"] is False

    reporting = command_center._serialize_presence(
        _presence_row(status="reporting", now=now), now=now
    )
    assert reporting["status"] == "reporting"
    assert reporting["is_stale"] is False
    assert reporting["is_working"] is False

    planning = command_center._serialize_presence(
        _presence_row(status="planning", now=now), now=now
    )
    assert planning["status"] == "planning"
    assert planning["is_stale"] is False
    assert planning["is_working"] is True

    idle_with_task = command_center._serialize_presence(
        _presence_row(status="idle", current_task_id=uuid4(), now=now), now=now
    )
    assert idle_with_task["is_working"] is False

    stale_supervisor = command_center._serialize_presence(
        _presence_row(status="observing", heartbeat_age=timedelta(minutes=16), now=now),
        now=now,
    )
    assert stale_supervisor["status"] == "stale"
    assert stale_supervisor["reported_status"] == "observing"
    assert stale_supervisor["is_stale"] is True
    assert stale_supervisor["is_working"] is False

    stale_planning = command_center._serialize_presence(
        _presence_row(status="planning", heartbeat_age=timedelta(minutes=20), now=now),
        now=now,
    )
    assert stale_planning["status"] == "stale"
    assert stale_planning["is_stale"] is True
    assert stale_planning["is_working"] is False

    missing_heartbeat = command_center._serialize_presence(
        _presence_row(status="observing", heartbeat_age=None, now=now), now=now
    )
    assert missing_heartbeat["status"] == "stale"
    assert missing_heartbeat["is_stale"] is True
    assert missing_heartbeat["is_working"] is False
