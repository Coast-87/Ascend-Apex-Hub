"""Contract tests for the asynchronous commander dialogue executor."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import Space
from app.platform import commander
from app.platform.command_center import executor
from app.platform.command_center.executor import normalize_dialogue_output
from app.platform.models import CommandCenterMessage, CommandCenterThread, OpConfig


def test_focused_dialogue_rejects_cross_op_task() -> None:
    result = normalize_dialogue_output(
        {
            "answer": "只处理当前题",
            "task_previews": [
                {"op_slug": "01-concatd", "title": "越界任务", "risk": "low"}
            ],
        },
        focus_op_slug="03-ctclossv2",
        allowed_ops={"01-concatd", "03-ctclossv2"},
        request_command=True,
    )
    assert result["task_previews"] == []
    assert result["rejected_items"][0]["reason"] == "COMMAND_SCOPE_VIOLATION"


def test_global_dialogue_requires_explicit_op_slug() -> None:
    result = normalize_dialogue_output(
        {"task_previews": [{"title": "没有题目"}]},
        focus_op_slug=None,
        allowed_ops={"03-ctclossv2"},
        request_command=True,
    )
    assert result["task_previews"] == []
    assert result["rejected_items"][0]["reason"] == "INVALID_TASK_SCOPE"


def test_low_risk_evidence_review_queues_without_measurement() -> None:
    result = normalize_dialogue_output(
        {
            "answer": "已准备下发",
            "task_previews": [
                {
                    "op_slug": "03-ctclossv2",
                    "task_kind": "COLLECT_EVIDENCE",
                    "title": "复核已有测量",
                    "risk": "low",
                    "priority": "120",
                }
            ],
        },
        focus_op_slug="03-ctclossv2",
        allowed_ops={"03-ctclossv2"},
        request_command=True,
    )
    task = result["task_previews"][0]
    assert task["execution_status"] == "queued"
    assert task["approval_status"] == "not_required"
    assert task["priority"] == 120
    assert result["requires_confirmation"] is False


def test_high_risk_or_advisory_command_stays_pending() -> None:
    high_risk = normalize_dialogue_output(
        {
            "task_previews": [
                {"op_slug": "03-ctclossv2", "title": "改主号", "risk": "high"}
            ]
        },
        focus_op_slug="03-ctclossv2",
        allowed_ops={"03-ctclossv2"},
        request_command=True,
    )
    assert high_risk["task_previews"][0]["execution_status"] == "proposed"
    assert high_risk["task_previews"][0]["approval_status"] == "pending"
    assert high_risk["requires_confirmation"] is True

    advisory = normalize_dialogue_output(
        {
            "task_previews": [
                {"op_slug": "03-ctclossv2", "title": "先观察", "risk": "low"}
            ]
        },
        focus_op_slug="03-ctclossv2",
        allowed_ops={"03-ctclossv2"},
        request_command=False,
    )
    assert advisory["task_previews"][0]["execution_status"] == "proposed"
    assert advisory["requires_confirmation"] is True


def test_directive_preview_is_scoped_and_priority_is_safe() -> None:
    result = normalize_dialogue_output(
        {
            "directive_previews": [
                {
                    "kind": "REQUEST_PROBE",
                    "title": "探针",
                    "body": "只测当前题",
                    "op_slug": "03-ctclossv2",
                    "priority": "not-a-number",
                },
                {
                    "kind": "REDIRECT",
                    "title": "跨题",
                    "op_slug": "01-concatd",
                },
            ]
        },
        focus_op_slug="03-ctclossv2",
        allowed_ops={"01-concatd", "03-ctclossv2"},
        request_command=False,
    )
    assert [item["title"] for item in result["directive_previews"]] == ["探针"]
    assert result["task_previews"][0]["priority"] == 80
    assert result["rejected_items"][0]["title"] == "跨题"


@pytest.mark.parametrize(
    ("kind", "risk"),
    [("FORCE_HANDOFF", "low"), ("REQUEST_PROBE", None), ("REQUEST_PROBE", "maybe")],
)
def test_model_cannot_lower_required_approval(kind, risk) -> None:
    result = normalize_dialogue_output(
        {"directive_previews": [{"kind": kind, "risk": risk, "op_slug": "focus"}]},
        focus_op_slug="focus",
        allowed_ops={"focus"},
        request_command=True,
    )
    assert result["task_previews"][0]["approval_status"] == "pending"
    assert result["directive_previews"][0]["risk"] == "high"


def test_paired_task_and_directive_share_stricter_risk() -> None:
    result = normalize_dialogue_output(
        {
            "task_previews": [
                {
                    "task_kind": "request-probe",
                    "title": "检查停滞",
                    "risk": "low",
                    "expected_signal": "完成三轮实测",
                },
            ],
            "directive_previews": [
                {"kind": "REQUEST_PROBE", "title": "检查停滞", "risk": "high"},
                {"kind": "ESCALATE_HUMAN", "title": "检查停滞", "risk": "low"},
            ],
        },
        focus_op_slug="focus",
        allowed_ops={"focus"},
        request_command=True,
    )
    assert [(item["kind"], item["risk"]) for item in result["directive_previews"]] == [
        ("REQUEST_PROBE", "high"),
        ("ESCALATE_HUMAN", "high"),
    ]
    assert len(result["task_previews"]) == 2
    task = result["task_previews"][0]
    assert task["expected_signal"] == "完成三轮实测"
    assert task["approval_status"] == "pending"


def test_empty_operator_catalog_rejects_dispatch() -> None:
    result = normalize_dialogue_output(
        {
            "task_previews": [
                {"title": "未登记", "task_kind": "REQUEST_PROBE", "risk": "low"}
            ]
        },
        focus_op_slug="missing",
        allowed_ops=set(),
        request_command=True,
    )
    assert not result["task_previews"]
    assert result["rejected_items"][0]["reason"] == "UNKNOWN_OP"


def test_markdown_json_is_supported_by_existing_parser() -> None:
    raw = "```json\n{" + '"answer":"ok","task_previews":[]' + "}\n```"
    parsed = commander._extract_json_object(raw)
    assert json.loads(json.dumps(parsed, ensure_ascii=False)) == {
        "answer": "ok",
        "task_previews": [],
    }


def test_invalid_json_parser_raises_value_error() -> None:
    with pytest.raises(ValueError):
        commander._extract_json_object("模型没有返回 JSON")


def test_legacy_directive_marker_is_idempotent_and_supports_multiple_kinds(
    monkeypatch,
) -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    from app.platform.command_center.executor import _persist_legacy_directive

    class _Scalars:
        def __init__(self, rows):
            self.rows = rows

        def all(self):
            return list(self.rows)

    class _Session:
        def __init__(self):
            self.rows = []

        def scalars(self, _statement):
            return _Scalars(self.rows)

    session = _Session()

    def serialized(row):
        return {
            "id": str(row.id),
            "op_slug": row.op_slug,
            "directive_kind": row.directive_kind,
            "title": row.title,
            "status": row.status,
        }

    monkeypatch.setattr(commander, "_serialize_directive", serialized)

    def create_directive(_session, _space_id, **kwargs):
        row = SimpleNamespace(
            id=uuid4(),
            op_slug=kwargs["op_slug"],
            directive_kind=kwargs["directive_kind"],
            title=kwargs["title"],
            status=kwargs["status"],
            criteria_json=kwargs["criteria"],
        )
        session.rows.append(row)
        return serialized(row)

    monkeypatch.setattr(commander, "create_directive", create_directive)
    space_id = uuid4()
    message_id = uuid4()
    first_preview = {
        "kind": "REQUEST_PROBE",
        "risk": "low",
        "title": "先做探针",
        "body": "测冷启动",
        "op_slug": "03-ctclossv2",
    }
    second_preview = {
        "kind": "REDIRECT",
        "risk": "low",
        "title": "切换方向",
        "body": "转向标量路径",
        "op_slug": "03-ctclossv2",
    }

    first = _persist_legacy_directive(
        session,
        space_id=space_id,
        message_id=message_id,
        preview=first_preview,
        active=False,
    )
    second = _persist_legacy_directive(
        session,
        space_id=space_id,
        message_id=message_id,
        preview=second_preview,
        active=False,
    )
    duplicate = _persist_legacy_directive(
        session,
        space_id=space_id,
        message_id=message_id,
        preview={**first_preview, "body": "模型重试后的同一指令"},
        active=False,
    )

    assert first and second and duplicate
    assert first["id"] != second["id"]
    assert duplicate["id"] == first["id"]
    assert len(session.rows) == 2
    assert session.rows[0].criteria_json["command_center_message_id"] == str(message_id)
    assert (
        session.rows[0].criteria_json["command_center_directive_key"]
        != session.rows[1].criteria_json["command_center_directive_key"]
    )


@pytest.fixture
def queued_message():
    url = os.environ.get("APEX_TEST_DB_URL")
    if not url:
        pytest.skip("APEX_TEST_DB_URL is required for executor integration tests")
    engine = create_engine(url)
    try:
        with Session(engine) as session, session.begin():
            space = Space(slug=f"commander-executor-{uuid4()}")
            session.add(space)
            session.flush()
            thread = CommandCenterThread(space_id=space.id)
            session.add(thread)
            session.flush()
            message = CommandCenterMessage(
                space_id=space.id,
                thread_id=thread.id,
                role="user",
                content="开始这项实验",
                response_json={"request_command": True, "actor_id": "test-actor"},
            )
            session.add(message)
            session.flush()
            space_id, message_id = space.id, message.id
        try:
            yield engine, message_id
        finally:
            with Session(engine) as session, session.begin():
                session.delete(session.get_one(Space, space_id))
    finally:
        engine.dispose()


def test_retry_preserves_request_and_ignores_old_worker_results(queued_message) -> None:
    engine, message_id = queued_message
    with Session(engine) as session, session.begin():
        assert executor.claim_next_message(session, message_id=message_id) == message_id

    executor._persist_failure(engine, message_id, 1, ValueError("temporary failure"))
    with Session(engine) as session, session.begin():
        message = session.get_one(CommandCenterMessage, message_id)
        assert message.response_json["request_command"] is True
        assert message.response_json["actor_id"] == "test-actor"
        assert message.response_json["retryable"] is True
        assert message.completed_at is None
        message.available_at = executor._now()
        assert executor.claim_next_message(session, message_id=message_id) == message_id

    executor._persist_success(
        engine, message_id, 1, {"payload": {"answer": "stale response"}}, {}
    )
    executor._persist_failure(engine, message_id, 1, ValueError("stale failure"))
    with Session(engine) as session:
        message = session.get_one(CommandCenterMessage, message_id)
        assert message.processing_status == "running"
        assert message.attempt_count == 2
        assert message.error_message == ""
        assert (
            session.scalar(
                select(CommandCenterMessage.id).where(
                    CommandCenterMessage.thread_id == message.thread_id,
                    CommandCenterMessage.role == "assistant",
                )
            )
            is None
        )

    executor._persist_success(
        engine, message_id, 2, {"payload": {"answer": "current response"}}, {}
    )
    executor._persist_failure(engine, message_id, 2, ValueError("duplicate failure"))
    with Session(engine) as session:
        message = session.get_one(CommandCenterMessage, message_id)
        assert message.processing_status == "completed"
        assert message.response_json["answer"] == "current response"
        assert message.response_json["request_command"] is True


def test_expired_final_claim_is_terminal(queued_message, monkeypatch) -> None:
    engine, message_id = queued_message
    stale_time = executor._now() - timedelta(seconds=executor.CLAIM_LEASE_SECONDS + 1)
    with Session(engine) as session, session.begin():
        message = session.get_one(CommandCenterMessage, message_id)
        message.processing_status = "running"
        message.attempt_count = executor.MAX_MESSAGE_ATTEMPTS - 1
        message.claimed_at = stale_time
        assert executor.claim_next_message(session, message_id=message_id) == message_id
        assert message.attempt_count == executor.MAX_MESSAGE_ATTEMPTS
        message.claimed_at = stale_time

    def load_message_payload(*_args):
        pytest.fail("an exhausted message must not execute again")

    monkeypatch.setattr(executor, "_load_message_payload", load_message_payload)
    assert executor.process_one_command_center_message(engine, message_id=message_id)
    assert not executor.process_one_command_center_message(
        engine, message_id=message_id
    )

    executor._persist_success(
        engine,
        message_id,
        executor.MAX_MESSAGE_ATTEMPTS,
        {"payload": {"answer": "late response"}},
        {},
    )
    with Session(engine) as session:
        message = session.get_one(CommandCenterMessage, message_id)
        assert message.processing_status == "failed"
        assert message.attempt_count == executor.MAX_MESSAGE_ATTEMPTS
        assert message.completed_at is not None
        assert message.response_json["request_command"] is True
        assert message.response_json["retryable"] is False
        assert message.error_message


def test_global_thread_single_message_focus_is_kept_through_dispatch(
    queued_message,
) -> None:
    engine, message_id = queued_message
    with Session(engine) as session, session.begin():
        message = session.get_one(CommandCenterMessage, message_id)
        thread = session.get_one(CommandCenterThread, message.thread_id)
        assert thread.focus_op_slug is None
        message.focus_op_slug = "focus"
        session.add_all(
            OpConfig(space_id=message.space_id, op_slug=slug, display_name=slug)
            for slug in ("focus", "another")
        )
        for slug, seconds in [("focus", -1), ("another", -1), ("focus", 1)]:
            session.add(
                CommandCenterMessage(
                    space_id=message.space_id,
                    thread_id=thread.id,
                    role="user",
                    content=f"{slug}:{seconds}",
                    focus_op_slug=slug,
                    created_at=message.created_at + timedelta(seconds=seconds),
                )
            )
        assert executor._message_focus(thread, message) == "focus"
        assert [
            row.content
            for row in session.scalars(executor._history_query(message, "focus"))
        ] == ["focus:-1"]
        assert executor.claim_next_message(session, message_id=message_id) == message_id

    executor._persist_success(
        engine,
        message_id,
        1,
        {
            "payload": {
                "answer": "只启动本题探针",
                "directive_previews": [
                    {"op_slug": slug, "kind": "REQUEST_PROBE", "risk": "low"}
                    for slug in ("focus", "another")
                ],
            }
        },
        {},
    )
    with Session(engine) as session:
        response = session.get_one(CommandCenterMessage, message_id).response_json
        assert response["scope_policy"] == "STRICT_OP"
        assert [item["op_slug"] for item in response["created_tasks"]] == ["focus"]
        assert response["created_tasks"][0]["status"] == "proposed"
        assert response["created_tasks"][0]["result"]["legacy_directive_id"]
        assert [item["status"] for item in response["legacy_directives"]] == [
            "pending_approval"
        ]
        assert response["rejected_items"][0]["reason"] == "COMMAND_SCOPE_VIOLATION"
