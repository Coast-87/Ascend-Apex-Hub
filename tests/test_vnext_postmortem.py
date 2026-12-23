"""Focused unit tests for Ascend Apex Hub vNext postmortem blueprint changes."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.mcp_remote import _normalize_wf_response
from app.platform.command_center.supervisor import build_supervisor_report
from app.platform.compute import (
    _clear_resolved_harness_alerts,
    _evaluate_dual_floor,
    _is_parse_failure,
)
from app.platform.judge import (
    _is_probe_only_run,
    get_effective_main_anchor,
    resolve_problem_object_id,
)
from app.platform.kb_audit import build_kb_audit_queue
from app.platform.probes import _classify_node_speed
from app.platform.ranking import (
    compute_weighted_score_gap,
    default_soft_probe_cap,
)
from clients import apex_edge


def test_resolve_problem_object_id_prefers_profile_and_falls_back() -> None:
    cfg = SimpleNamespace(
        op_slug="02-confusiontransposed",
        problem_id="2323",
        bench_profile_json={"problem_object_id": "aaaaaaaaaaaaaaaaaaaaaaaa"},
    )
    assert resolve_problem_object_id(cfg) == "aaaaaaaaaaaaaaaaaaaaaaaa"

    cfg_fallback = SimpleNamespace(
        op_slug="02-confusiontransposed",
        problem_id="2323",
        bench_profile_json={},
    )
    assert resolve_problem_object_id(cfg_fallback) == "6ad9878b3ff2fef7e8fe31c1"
    assert resolve_problem_object_id(None, "02-confusiontransposed") == (
        "6ad9878b3ff2fef7e8fe31c1"
    )


def test_get_effective_main_anchor_separates_live_and_peak() -> None:
    st = SimpleNamespace(
        main_best_score=73.27,
        dossier_json={
            "score_tracking": {
                "live_main_score": 70.64,
                "peak_recorded_score": 73.27,
            }
        },
    )
    live, peak = get_effective_main_anchor(st)
    assert live == pytest.approx(70.64)
    assert peak == pytest.approx(73.27)


def test_parse_bench_output_supports_json_and_equals_formats() -> None:
    parsed_eq = apex_edge._parse_bench_output("RESULT geomean_us=12.345 ok")
    assert parsed_eq["latency_us"] == pytest.approx(12.345)

    parsed_geomean = apex_edge._parse_bench_output("summary geomean=9.87")
    assert parsed_geomean["latency_us"] == pytest.approx(9.87)

    parsed_json = apex_edge._parse_bench_output(
        'log line\n{"geomean_us": 10.5, "weighted_geomean_us": 8.2, '
        '"profile_version": 3, "large_shape_tbe_ratio": 0.97, '
        '"bucket_latencies": {"TINY": 4.0, "LARGE": 20.0}}'
    )
    assert parsed_json["latency_us"] == pytest.approx(10.5)
    assert parsed_json["weighted_latency_us"] == pytest.approx(8.2)
    assert parsed_json["profile_version"] == 3
    assert parsed_json["large_shape_tbe_ratio"] == pytest.approx(0.97)
    assert parsed_json["bucket_latencies"] == {"TINY": 4.0, "LARGE": 20.0}


def test_abba_protocol_runs_warmup_base_cand_cand_base(monkeypatch, tmp_path) -> None:
    base_dir = tmp_path / "base"
    cand_dir = tmp_path / "cand"
    for d in (base_dir, cand_dir):
        d.mkdir()
        (d / "build.sh").touch()
        (d / "rmit_bench.sh").touch()

    calls: list[str] = []
    # warmup=12, base_1=10, cand_1=8, cand_2=8, base_2=10 -> proxy=1.25
    seq = iter(
        [
            '{"geomean_us": 12.0, "weighted_geomean_us": 12.0}',
            '{"geomean_us": 10.0, "weighted_geomean_us": 10.0, "bucket_latencies": {"TINY": 5.0}}',
            '{"geomean_us": 8.0, "weighted_geomean_us": 7.5, "bucket_latencies": {"TINY": 4.0}}',
            '{"geomean_us": 8.0, "weighted_geomean_us": 7.5, "bucket_latencies": {"TINY": 4.0}}',
            '{"geomean_us": 10.0, "weighted_geomean_us": 10.0, "bucket_latencies": {"TINY": 5.0}}',
        ]
    )

    def fake_run(cmd, *, cwd, env, timeout):
        if "rmit_bench.sh" not in cmd[-1]:
            return 0, "", "", 1.0
        calls.append(cwd.name)
        return 0, next(seq), "", 1.0

    monkeypatch.setattr(apex_edge, "_run_cmd_with_capture", fake_run)
    monkeypatch.setattr(apex_edge.shutil, "which", lambda _n: "/fake/mssanitizer")

    res = apex_edge.run_npu_pipeline(
        job={"bench_profile": {"bucket_weights": {"TINY": 0.7}, "profile_version": 2}},
        workdir=cand_dir,
        base_dir=base_dir,
        device_id=0,
        env_info={"npu_smi_available": True},
        require_baseline=True,
    )
    assert calls == ["base", "base", "cand", "cand", "base"]
    assert res["measurement_protocol"] == "ABBA"
    assert res["baseline_latency_us"] == pytest.approx(10.0)
    assert res["latency_us"] == pytest.approx(8.0)
    assert res["local_proxy"] == pytest.approx(1.25)
    assert res["weighted_proxy"] == pytest.approx(10.0 / 7.5, rel=1e-3)
    assert res["profile_version"] == 2
    assert res["bucket_deltas"]["TINY"]["regression_pct"] == pytest.approx(-20.0)


def test_dual_floor_blocks_high_weight_regression_and_tbe_floor() -> None:
    cfg = SimpleNamespace(large_shape_threshold_ratio=0.95)
    failures = _evaluate_dual_floor(
        {
            "bucket_deltas": {"TINY": {"weight": 0.6, "regression_pct": 4.2}},
            "large_shape_tbe_ratio": 0.91,
        },
        cfg,
    )
    assert any("high_weight_bucket_regression:TINY" in f for f in failures)
    assert any("large_shape_below_tbe_floor" in f for f in failures)
    # Fail closed when telemetry is missing (both checks required)
    assert _evaluate_dual_floor({}, cfg) == [
        "missing_dual_floor_telemetry:bucket_deltas",
        "missing_dual_floor_telemetry:large_shape_tbe_ratio",
    ]
    assert _evaluate_dual_floor(
        {"bucket_deltas": {"TINY": {"weight": 0.5, "regression_pct": 0.0}}}, cfg
    ) == ["missing_dual_floor_telemetry:large_shape_tbe_ratio"]
    assert _evaluate_dual_floor({"large_shape_tbe_ratio": 0.97}, cfg) == [
        "missing_dual_floor_telemetry:bucket_deltas"
    ]


def test_normalize_wf_response_hoists_probe_id_and_flips_ok_on_error() -> None:
    nested = _normalize_wf_response(
        {"action": "IN_FLIGHT_WAIT", "in_flight_record": {"id": "p-123"}}
    )
    assert nested["ok"] is True
    assert nested["probe_id"] == "p-123"
    assert nested["run_id"] is None
    assert nested["error_code"] is None

    err_payload = _normalize_wf_response({"error_code": "PARSE_ERROR"})
    assert err_payload["ok"] is False
    assert err_payload["error_code"] == "PARSE_ERROR"


def test_problem_object_ids_stay_in_sync_with_ranking() -> None:
    from app.platform.ranking import DEFAULT_CONTEST_OPS

    ranking_map = {
        str(op["problem_id"]): op["problem_object_id"] for op in DEFAULT_CONTEST_OPS
    }
    assert apex_edge.CANNJUDGE_PROBLEM_OBJECT_IDS == ranking_map


def test_abba_fails_when_b2_fails(monkeypatch, tmp_path) -> None:
    base_dir = tmp_path / "base"
    cand_dir = tmp_path / "cand"
    for d in (base_dir, cand_dir):
        d.mkdir()
        (d / "build.sh").touch()
        (d / "rmit_bench.sh").touch()

    # warmup=ok, b1=ok, c1=ok, c2=ok, b2=FAIL
    outcomes = iter(
        [
            (0, '{"geomean_us": 12.0}', "", 1.0),
            (0, '{"geomean_us": 10.0}', "", 1.0),
            (0, '{"geomean_us": 8.0}', "", 1.0),
            (0, '{"geomean_us": 8.0}', "", 1.0),
            (1, '{"geomean_us": 99.0}', "oom", 1.0),
        ]
    )

    def fake_run(cmd, *, cwd, env, timeout):
        if "rmit_bench.sh" not in cmd[-1]:
            return 0, "", "", 1.0
        return next(outcomes)

    monkeypatch.setattr(apex_edge, "_run_cmd_with_capture", fake_run)
    monkeypatch.setattr(apex_edge.shutil, "which", lambda _n: "/fake/mssanitizer")

    res = apex_edge.run_npu_pipeline(
        job={},
        workdir=cand_dir,
        base_dir=base_dir,
        device_id=0,
        env_info={"npu_smi_available": True},
        require_baseline=True,
    )
    assert res["status"] == "failed"
    assert res["failed_stage"] == "rmit_bench"


def test_parse_failure_and_alert_auto_clear() -> None:
    assert _is_parse_failure("failed", "parse_error", {}) is True
    assert _is_parse_failure("passed", "done", {"failure_class": "PARSE_ERROR"}) is True

    st = SimpleNamespace(
        dossier_json={
            "infra_alerts": [
                {"code": "missing_bench_harness", "status": "active"},
                {"code": "disk_low", "status": "active"},
            ]
        }
    )
    _clear_resolved_harness_alerts(st, datetime.now(UTC))
    alerts = st.dossier_json["infra_alerts"]
    assert alerts[0]["status"] == "resolved"
    assert alerts[0]["resolved_at"]
    assert alerts[1]["status"] == "active"


def test_kb_audit_queue_single_variable_discipline() -> None:
    src = """
    SetKernelType(KERNEL_TYPE_AIV_ONLY);
    int cores = GetCoreNumAiv() / 2;
    """
    audit = build_kb_audit_queue(
        source_text=src,
        archetype="TINY_BOUND",
        headroom_map=[{"size_band": "TINY", "weight": 0.7}],
        limit=5,
    )
    assert audit["max_kb_rules_per_run"] == 1
    assert audit["source_inspected"] is True
    rule_ids = [item["rule_id"] for item in audit["queue"]]
    assert rule_ids[0] == "ovr-001"
    assert "neg-001" in rule_ids
    assert all(item["must_run_solo"] is True for item in audit["queue"])


def test_weighted_gap_and_soft_cap_and_speed_band() -> None:
    assert compute_weighted_score_gap(
        live_main_score=70.64,
        target_score=80.64,
        leader_score_clean=95.0,
        difficulty_weight=3,
    ) == pytest.approx(30.0)
    assert default_soft_probe_cap(1) == 20
    assert default_soft_probe_cap(3) is None

    rec_fast = SimpleNamespace(
        raw_metrics_json={"vis_score": 78.5}, node_noise_tag=None
    )
    rec_slow = SimpleNamespace(
        raw_metrics_json={"vis_score": 66.0}, node_noise_tag=None
    )
    assert _classify_node_speed(rec_fast) == "fast_node"
    assert _classify_node_speed(rec_slow) == "slow_node"
    assert _classify_node_speed(rec_fast, baseline_vis_score=78.0) == "mid_node"

    run_probe_only = SimpleNamespace(
        id=uuid4(),
        pmu_summary_json={"_probe_only": True},
        strategy_tag="probe_only:shape_bisect",
    )
    assert _is_probe_only_run(run_probe_only) is True


def test_supervisor_counts_only_unresolved_infra_alerts() -> None:
    report = build_supervisor_report(
        {
            "op_slug": "02-confusiontransposed",
            "state": {
                "no_gain_streak": 0,
                "counterexample_streak": 0,
                "bench_mode": "NORMAL",
                "dossier_json": {
                    "infra_alerts": [
                        {
                            "code": "missing_bench_harness",
                            "status": "resolved",
                            "resolved_at": "2026-12-23T00:00:00Z",
                        },
                        {"code": "disk_low", "status": "active"},
                    ]
                },
            },
            "tasks": [],
            "reports": [],
        }
    )
    alert_fact = next(
        f for f in report["facts"] if f["name"] == "active_infra_alert_count"
    )
    assert alert_fact["value"] == 1


def test_shape_bisect_xray_patch_template_is_valid_unified_diff() -> None:
    from app.platform.snapshots import validate_unified_diff
    from app.platform.workflow import _build_shape_bisect_xray_patch

    patch = _build_shape_bisect_xray_patch(
        "02-confusiontransposed",
        14,
        "xray:tiny_le16k",
        xray_spec={
            "bucket_key": "tiny_le16k",
            "predicate": "totalBytes <= 16384",
            "delay_ms": 100,
        },
    )
    ok, reason = validate_unified_diff(patch)
    assert ok is True, reason
    assert "xray_probe.json" in patch
    assert '"delay_ms": 100' in patch


def test_fetch_cannjudge_problem_ranking_parses_scores_and_cutoff(monkeypatch) -> None:
    from app.platform import ranking

    class _FakeResp:
        status_code = 200

        def json(self):
            rows = [
                {
                    "rank": i,
                    "score": 100.0 - i,
                    "user": {"_id": f"u{i}", "username": f"team{i}"},
                }
                for i in range(1, 13)
            ]
            return {"rows": rows, "pages": 1}

    class _FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, _url, headers=None):
            return _FakeResp()

    monkeypatch.setattr(ranking.httpx, "Client", _FakeClient)
    res = ranking.fetch_cannjudge_problem_ranking(
        "6ad9878b3ff2fef7e8fe31c1", team_name="team5"
    )
    assert res.ok is True
    assert res.data["leader_score"] == pytest.approx(99.0)
    assert res.data["target_cutoff"] == pytest.approx(90.0)
    assert res.data["main_best_score"] == pytest.approx(95.0)
    assert res.data["online_rank"] == 5

    # Reject non-24-hex problem_object_id to prevent path injection
    bad = ranking.fetch_cannjudge_problem_ranking("../admin")
    assert bad.ok is False and bad.error == "invalid problem_object_id"


def test_effective_cooldown_seconds_respects_env(monkeypatch) -> None:
    from app.platform.judge import _effective_cooldown_seconds

    monkeypatch.setenv("APEX_JUDGE_COOLDOWN_SECONDS", "90")
    assert _effective_cooldown_seconds(SimpleNamespace()) == 90
    monkeypatch.delenv("APEX_JUDGE_COOLDOWN_SECONDS", raising=False)
    assert _effective_cooldown_seconds(SimpleNamespace()) == 180


def test_compute_vis_score_from_times() -> None:
    from app.platform.judge import _compute_vis_score

    assert _compute_vis_score(
        {"case_1": 10.0, "case_2": 20.0},
        {"case_1": 8.0, "case_2": 10.0},
    ) == pytest.approx(65.0)
    assert _compute_vis_score({}, {"case_1": 8.0}) is None
    assert _compute_vis_score({"case_1": 0.0}, {"case_1": 8.0}) is None
