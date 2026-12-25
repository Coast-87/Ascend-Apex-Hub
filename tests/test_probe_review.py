"""Synthetic records only. The optional review must never change a probe decision."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.platform.models import JudgeSubmission, ProbeFact, ProbeRecord
from app.platform.probe_review import _scenario, build_review


def _pair():
    submission = JudgeSubmission(
        id=uuid4(),
        space_id=uuid4(),
        op_slug="demo",
        action="probe",
        target_kind="probe",
        attempt_no=1,
        run_id=uuid4(),
        submission_id="synthetic",
        queue_status="completed",
        status="Pass",
        score=68,
        total_attempts=1,
        vis_times_json={f"case_{i}": 3 for i in range(1, 6)},
        best_times_json={f"case_{i}": 2 for i in range(1, 6)},
    )
    probe = ProbeRecord(
        id=uuid4(),
        space_id=submission.space_id,
        op_slug="demo",
        status="completed",
        attempt_no=1,
        run_id=submission.run_id,
        submission_id=submission.submission_id,
        score=submission.score,
        vis_times_json=submission.vis_times_json,
        raw_metrics_json={"hit": True},
        total_attempts=1,
    )
    return probe, submission


def test_multiple_claims_per_receipt_and_missing_page():
    probe, sub = _pair()
    twin, _ = _pair()
    twin.space_id = probe.space_id
    twin.run_id = probe.run_id
    facts = [
        ProbeFact(
            id=uuid4(),
            probe_record_id=probe.id,
            space_id=sub.space_id,
            op_slug="demo",
            status="verified",
        )
        for _ in range(5)
    ]
    facts[3].status = "deprecated"
    facts[4].op_slug = "other"
    calls = iter([[probe], [sub]])
    result = build_review(
        SimpleNamespace(scalars=lambda _: next(calls)),
        sub.space_id,
        [twin],
        facts,
        "evidence",
    )
    assert result["linked_receipt_count"] == 1
    source = result["sources"][0]
    assert "scenario" not in source
    assert sum(len(r["fact_ids"]) for r in source["records"]) == 3
    assert result["unlinked_fact_ids"] == [str(facts[4].id)]
    assert "hit" not in source


@pytest.mark.parametrize(
    "field,value",
    [
        ("space_id", uuid4()),
        ("op_slug", "other"),
        ("status", "failed"),
        ("run_id", uuid4()),
        ("score", 69),
        ("queue_status", "queued"),
        ("action", "promote_main"),
        ("total_attempts", 3),
        ("vis_times_json", {"case_1": 4}),
    ],
)
def test_no_fallback_to_mismatched_receipt(field, value):
    probe, sub = _pair()
    setattr(sub, field, value)
    r = build_review(
        SimpleNamespace(scalars=lambda _: [sub]),
        probe.space_id,
        [probe],
        [],
        "log1p5_5_of_50",
    )
    assert not r["linked_receipt_count"]
    assert "scenario" not in r["sources"][0]


@pytest.mark.parametrize(
    "field,value",
    [
        ("judge_submission_id", uuid4()),
        ("status", "running"),
        ("total_attempts", 2),
        ("is_noise_only", True),
    ],
)
def test_unusable_source(field, value):
    probe, sub = _pair()
    setattr(probe, field, value)
    r = build_review(
        SimpleNamespace(scalars=lambda _: [sub]),
        probe.space_id,
        [probe],
        [],
        "evidence",
    )
    assert not r["linked_receipt_count"]


def test_attempt_and_aggregate_do_not_double_count():
    probe, sub = _pair()
    probe.raw_metrics_json = {"_judge_sample": True}
    probe.judge_submission_id = sub.id
    probe.total_attempts = sub.total_attempts = 3
    aggregate = ProbeRecord(
        id=uuid4(),
        space_id=sub.space_id,
        status="completed",
        op_slug="demo",
        total_attempts=3,
    )
    r = build_review(
        SimpleNamespace(scalars=lambda _: [sub]),
        probe.space_id,
        [aggregate, probe],
        [],
        "log1p5_5_of_50",
    )
    assert r["linked_receipt_count"] == 1
    assert r["sources"][0]["reason"] == "aggregate"
    assert r["sources"][1]["scenario"]["hidden_mean"] == 70


@pytest.mark.parametrize(
    "field,value", [("target_kind", "main"), ("attempt_no", 2), ("total_attempts", 2)]
)
def test_explicit_reference_does_not_override_conflicting_metadata(field, value):
    probe, sub = _pair()
    probe.raw_metrics_json = {"_judge_sample": True}
    probe.judge_submission_id = sub.id
    setattr(sub, field, value)
    result = build_review(
        SimpleNamespace(scalars=lambda _: [sub]),
        probe.space_id,
        [probe],
        [],
        "log1p5_5_of_50",
    )
    assert result["sources"][0]["reason"] == "ineligible_receipt"
    assert "scenario" not in result["sources"][0]


@pytest.mark.parametrize("invalid", [None, True, -1, 101, float("nan"), "68"])
def test_invalid_total_is_not_inferred(invalid):
    _, sub = _pair()
    sub.score = invalid
    assert _scenario(sub) == {"unavailable": "invalid_total"}


def test_historical_scenario_and_cap():
    _, sub = _pair()
    result = _scenario(sub)
    assert result == dict(
        total=68,
        public_points={
            f"case_{i}": {"time": 3, "tbest": 2, "score": 50} for i in range(1, 6)
        },
        public_mean=50,
        public_contribution=5,
        hidden_remainder=63,
        hidden_mean=70,
    )
    sub.vis_times_json["case_1"] = 1
    assert _scenario(sub)["public_contribution"] == 6
    sub.score = 0
    assert _scenario(sub) == {"unavailable": "inconsistent_total"}


@pytest.mark.parametrize(
    "invalid", [None, False, 0, -1, float("inf"), float("nan"), "12"]
)
def test_no_silent_partial_scores(invalid):
    _, sub = _pair()
    sub.best_times_json["case_1"] = invalid
    assert _scenario(sub) == {"unavailable": "invalid_point"}
    del sub.best_times_json["case_1"]
    assert _scenario(sub) == {"unavailable": "incomplete_or_unmatched_points"}
