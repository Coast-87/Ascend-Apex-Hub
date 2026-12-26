"""Behavior tests for the per-op supervisor runner seam."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.platform.command_center.supervisor import (
    build_supervisor_report,
    probe_agent_id,
    should_emit_report,
    supervisor_agent_id,
)


def snapshot(*, no_gain=0, counterexamples=0, bench_mode="NORMAL", tasks=None):
    return {
        "op_slug": "03-ctclossv2",
        "state": {
            "no_gain_streak": no_gain,
            "counterexample_streak": counterexamples,
            "bench_mode": bench_mode,
        },
        "tasks": tasks or [],
        "reports": [],
    }


def test_supervisor_is_strictly_named_per_op() -> None:
    assert supervisor_agent_id("03-ctclossv2") == "supervisor-03-ctclossv2"
    assert probe_agent_id("03-ctclossv2") == "probe-agent-03-ctclossv2"


def test_supervisor_requests_review_after_three_no_gain_rounds() -> None:
    report = build_supervisor_report(snapshot(no_gain=3))
    assert report["report_kind"] == "stagnation"
    assert report["agent_status"] == "planning"
    assert report["follow_up"]["task_kind"] == "COLLECT_EVIDENCE"
    assert report["follow_up"]["target_path"] == "stagnation_diag:03-ctclossv2"
    facts = {f["name"]: f["value"] for f in report["facts"]}
    assert facts["needs_deep_diagnosis"] is True
    assert report["op_slug"] == "03-ctclossv2"


def test_supervisor_blocks_when_op_is_halted_for_human() -> None:
    report = build_supervisor_report(snapshot(bench_mode="HALT_FOR_HUMAN"))
    assert report["report_kind"] == "blocked"
    assert report["agent_status"] == "blocked"
    assert report["follow_up"] is None


def test_supervisor_reports_progress_for_active_task() -> None:
    report = build_supervisor_report(
        snapshot(
            tasks=[
                {"status": "running", "priority": 75, "title": "单变量实验"},
                {"status": "queued", "priority": 50, "title": "证据收集"},
            ]
        )
    )
    assert report["report_kind"] == "progress"
    assert report["agent_status"] == "waiting_eval"
    assert report["priority"] == 75


def test_unchanged_report_is_suppressed_during_cooldown() -> None:
    now = datetime.now(UTC)
    report = build_supervisor_report(snapshot())

    class Previous:
        summary = report["summary"]
        created_at = now - timedelta(minutes=1)

    assert should_emit_report(Previous(), report, now=now) is False
    Previous.created_at = now - timedelta(minutes=6)
    assert should_emit_report(Previous(), report, now=now) is True
