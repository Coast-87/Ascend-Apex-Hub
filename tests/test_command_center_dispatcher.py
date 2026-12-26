"""Behavior contracts for the Command Center task dispatcher seam."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Space
from app.platform.command_center.dispatcher import (
    _link_probe_to_task,
    _probe_dispatch_outcome,
    build_probe_request,
    classify_task_kind,
    close_linked_probe_tasks,
)
from app.platform.models import CommandCenterTask, ProbeRecord


def test_classifies_probe_task_labels() -> None:
    assert classify_task_kind("REQUEST_PROBE") == "probe"
    assert classify_task_kind("hidden_score", "精准探针") == "probe"
    assert classify_task_kind("work", "探针二分") == "manual"
    assert classify_task_kind("custom") == "probe"


def test_classifies_experiment_and_manual_tasks() -> None:
    assert classify_task_kind("RUN_EXPERIMENT") == "experiment"
    assert classify_task_kind("COLLECT_EVIDENCE") == "collect_evidence"
    assert classify_task_kind("REDIRECT", "切换方向") == "manual"


def test_build_probe_request_is_bounded_and_explicit() -> None:
    request = build_probe_request(
        {
            "op_slug": "03-ctclossv2",
            "task_kind": "shape_bisect",
            "target_path": "T=256,U=64",
            "hypothesis": "验证 UB 容量瓶颈",
            "mechanism_tags": ["ub", "shape"],
            "target_agent_id": "probe-03",
        }
    )
    assert request == {
        "op_slug": "03-ctclossv2",
        "probe_kind": "shape_bisect",
        "target_signature": "T=256,U=64",
        "hypothesis": "验证 UB 容量瓶颈",
        "mechanism_tags": ["ub", "shape"],
        "author_name": "probe-03",
    }


def test_unknown_probe_kind_defaults_to_hidden_score() -> None:
    request = build_probe_request(
        {"op_slug": "03-ctclossv2", "task_kind": "REQUEST_PROBE", "title": "冷热标量"}
    )
    assert request["probe_kind"] == "hidden_score"
    assert request["target_signature"] == "冷热标量"


def test_probe_kind_normalizes_dash_and_space_forms() -> None:
    dashed = build_probe_request(
        {
            "op_slug": "03-ctclossv2",
            "task_kind": "shape-bisect",
            "target_signature": "T=256",
        }
    )
    spaced = build_probe_request(
        {
            "op_slug": "03-ctclossv2",
            "task_kind": "shape bisect",
            "target_signature": "T=512",
        }
    )
    assert dashed["probe_kind"] == "shape_bisect"
    assert spaced["probe_kind"] == "shape_bisect"


def test_probe_request_requires_target_signature() -> None:
    with pytest.raises(ApiError) as exc_info:
        build_probe_request({"op_slug": "03-ctclossv2", "task_kind": "REQUEST_PROBE"})
    assert exc_info.value.code == "INVALID_PROBE_SIGNATURE"


def test_probe_request_carries_legacy_directive_id() -> None:
    directive_id = uuid4()
    request = build_probe_request(
        {
            "op_slug": "03-ctclossv2",
            "task_kind": "REQUEST_PROBE",
            "target_signature": "shape=T256",
            "result_json": {"legacy_directive_id": str(directive_id)},
        }
    )
    assert request["directive_id"] == directive_id


def test_probe_request_rejects_invalid_legacy_directive_id() -> None:
    with pytest.raises(ApiError) as exc_info:
        build_probe_request(
            {
                "op_slug": "03-ctclossv2",
                "task_kind": "REQUEST_PROBE",
                "target_signature": "shape=T256",
                "result_json": {"legacy_directive_id": "bad-id"},
            }
        )
    assert exc_info.value.code == "INVALID_DIRECTIVE_ID"


def test_probe_rejection_is_blocked_instead_of_waiting() -> None:
    status, summary, reason = _probe_dispatch_outcome(
        {"action": "REJECTED", "message": "BAN_HYPOTHESIS"},
    )
    assert status == "blocked"
    assert "REJECTED" in summary
    assert "BAN_HYPOTHESIS" in reason


def test_probe_success_actions_wait_for_evidence() -> None:
    for action in ("PROCEED", "IN_FLIGHT_WAIT", "DUPLICATE_REUSED"):
        status, _, reason = _probe_dispatch_outcome({"action": action})
        assert status == "waiting_evidence"
        assert reason == ""


def test_probe_link_keeps_directive_id_without_probe_payload() -> None:
    class Task:
        result_json = {"existing": True}

    task = Task()
    _link_probe_to_task(task, {"directive_id": str(uuid4())})
    assert task.result_json["existing"] is True
    assert "directive_id" in task.result_json


def test_probe_completion_acknowledges_only_bound_queued_tasks() -> None:
    url = os.environ.get("APEX_TEST_DB_URL")
    if not url:
        pytest.skip("APEX_TEST_DB_URL is required for dispatcher integration tests")
    engine = create_engine(url)
    try:
        with Session(engine) as session:
            space = Space(slug=f"commander-dispatcher-{uuid4()}")
            session.add(space)
            session.flush()
            probe = ProbeRecord(
                space_id=space.id,
                op_slug="03-ctclossv2",
                target_signature="synthetic-shape",
                status="failed",
            )
            session.add(probe)
            session.flush()
            direct_link = {"probe_id": str(probe.id)}
            tasks = [
                CommandCenterTask(
                    space_id=space.id,
                    op_slug=op_slug,
                    task_kind="REQUEST_PROBE",
                    title="合成探针任务",
                    status="queued",
                    approval_status=approval,
                    result_json=binding,
                )
                for op_slug, approval, binding in (
                    (probe.op_slug, "approved", direct_link),
                    (probe.op_slug, "not_required", {"probe": {"id": str(probe.id)}}),
                    (probe.op_slug, "approved", {}),
                    (probe.op_slug, "approved", {"probe_id": str(uuid4())}),
                    (probe.op_slug, "pending", direct_link),
                    ("01-concatd", "approved", direct_link),
                )
            ]
            session.add_all(tasks)
            session.flush()

            close_linked_probe_tasks(session, space.id, probe, actor_name="test")

            for task in tasks[:2]:
                assert task.status == "failed"
                assert task.acknowledged_at is not None
            for task in tasks[2:]:
                assert task.status == "queued"
                assert task.acknowledged_at is None
                assert task.target_agent_id == ""
    finally:
        engine.dispose()
