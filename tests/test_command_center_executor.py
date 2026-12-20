"""Contract tests for the asynchronous commander dialogue executor."""

from __future__ import annotations

import json

import pytest

from app.platform import commander
from app.platform.command_center.executor import normalize_dialogue_output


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


def test_low_risk_formal_command_is_queued_without_confirmation() -> None:
    result = normalize_dialogue_output(
        {
            "answer": "已准备下发",
            "task_previews": [
                {
                    "op_slug": "03-ctclossv2",
                    "title": "做单变量 A/B",
                    "risk": "low",
                    "priority": "120",
                }
            ],
        },
        focus_op_slug="03-ctclossv2",
        allowed_ops=set(),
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
        allowed_ops=set(),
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
        allowed_ops=set(),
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
