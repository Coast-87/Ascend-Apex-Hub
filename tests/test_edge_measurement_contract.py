from unittest.mock import Mock

import pytest

from clients import apex_edge


def test_ab_verify_without_executable_measurement_is_inconclusive(
    monkeypatch, tmp_path
):
    def skipped_pipeline(**_kwargs):
        return {
            "status": "skipped",
            "measurement_status": "skipped",
            "reason": "no_executable_npu_measurement",
        }

    monkeypatch.setattr(apex_edge, "run_npu_pipeline", skipped_pipeline)
    result = apex_edge.run_ab_verify(
        job={},
        cand_dir=tmp_path / "candidate",
        base_dir=tmp_path / "baseline",
        device_id=0,
        env_info={},
    )

    assert result["status"] == "inconclusive"
    assert result["measurement_status"] == "inconclusive"
    assert result["winner_rule_id"] is None


def test_ab_verify_infrastructure_failure_is_classified(monkeypatch, tmp_path):
    def failed_pipeline(**_kwargs):
        return {"status": "failed", "reason": "device connection timeout"}

    monkeypatch.setattr(apex_edge, "run_npu_pipeline", failed_pipeline)
    result = apex_edge.run_ab_verify(
        job={},
        cand_dir=tmp_path / "candidate",
        base_dir=tmp_path / "baseline",
        device_id=0,
        env_info={},
    )

    assert result["status"] == "failed"
    assert result["failure_class"] == "infrastructure"


def test_custom_ab_report_without_paired_samples_cannot_choose_winner(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        apex_edge,
        "_run_custom_eval_cmd",
        lambda *_args, **_kwargs: {
            "status": "passed",
            "measurement_status": "measured",
            "ab_passed": True,
        },
    )
    result = apex_edge.run_ab_verify(
        job={"payload": {"candidate_rule_id": "candidate"}},
        cand_dir=tmp_path / "candidate",
        base_dir=tmp_path / "baseline",
        device_id=0,
        env_info={},
        eval_cmd="custom-eval",
    )

    assert result["status"] == "inconclusive"
    assert result["winner_rule_id"] is None


def test_custom_ab_report_with_skipped_stage_cannot_choose_winner(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        apex_edge,
        "_run_custom_eval_cmd",
        lambda *_args, **_kwargs: {
            "status": "passed",
            "measurement_status": "measured",
            "ab_passed": True,
            "a_times_us": [10.0],
            "b_times_us": [9.0],
            "stages": {"memcheck": {"passed": True, "skipped": True}},
        },
    )
    result = apex_edge.run_ab_verify(
        job={"payload": {"candidate_rule_id": "candidate"}},
        cand_dir=tmp_path / "candidate",
        base_dir=tmp_path / "baseline",
        device_id=0,
        env_info={},
        eval_cmd="custom-eval",
    )

    assert result["status"] == "inconclusive"
    assert result["winner_rule_id"] is None


def test_custom_ab_non_pass_status_clears_reported_winner(monkeypatch, tmp_path):
    monkeypatch.setattr(
        apex_edge,
        "_run_custom_eval_cmd",
        lambda *_args, **_kwargs: {
            "status": " FAILED ",
            "measurement_status": "measured",
            "a_times_us": [10.0],
            "b_times_us": [9.0],
            "winner_rule_id": "untrusted",
        },
    )
    result = apex_edge.run_ab_verify(
        job={"payload": {"candidate_rule_id": "candidate"}},
        cand_dir=tmp_path / "candidate",
        base_dir=tmp_path / "baseline",
        device_id=0,
        env_info={},
        eval_cmd="custom-eval",
    )

    assert result["status"] == " FAILED "
    assert result["winner_rule_id"] is None


def test_custom_ab_non_measured_status_clears_reported_winner(monkeypatch, tmp_path):
    monkeypatch.setattr(
        apex_edge,
        "_run_custom_eval_cmd",
        lambda *_args, **_kwargs: {
            "status": "passed",
            "measurement_status": "failed",
            "a_times_us": [10.0],
            "b_times_us": [9.0],
            "winner_rule_id": "untrusted",
        },
    )
    result = apex_edge.run_ab_verify(
        job={"payload": {"candidate_rule_id": "candidate"}},
        cand_dir=tmp_path / "candidate",
        base_dir=tmp_path / "baseline",
        device_id=0,
        env_info={},
        eval_cmd="custom-eval",
    )

    assert result["status"] == "inconclusive"
    assert result["winner_rule_id"] is None


def test_custom_ab_verdict_uses_paired_samples_not_reported_fields(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        apex_edge,
        "_run_custom_eval_cmd",
        lambda *_args, **_kwargs: {
            "status": "passed",
            "measurement_status": "measured",
            "a_times_us": [10.0, 20.0, 30.0],
            "b_times_us": [9.0, 18.0, 27.0],
            "ab_passed": "false",
            "speedup_geomean": 0.5,
            "winner_rule_id": "incumbent",
        },
    )
    result = apex_edge.run_ab_verify(
        job={
            "payload": {
                "candidate_rule_id": "candidate",
                "incumbent_rule_id": "incumbent",
                "rounds": 3,
            }
        },
        cand_dir=tmp_path / "candidate",
        base_dir=tmp_path / "baseline",
        device_id=0,
        env_info={},
        eval_cmd="custom-eval",
    )

    assert result["winner_rule_id"] == "candidate"
    assert result["speedup_geomean"] == 1.1111

    monkeypatch.setattr(
        apex_edge,
        "_run_custom_eval_cmd",
        lambda *_args, **_kwargs: {
            "status": "passed",
            "measurement_status": "measured",
            "a_times_us": [9.0, 18.0, 27.0],
            "b_times_us": [10.0, 20.0, 30.0],
        },
    )
    result = apex_edge.run_ab_verify(
        job={
            "payload": {
                "candidate_rule_id": "candidate",
                "incumbent_rule_id": "incumbent",
                "rounds": 3,
            }
        },
        cand_dir=tmp_path / "candidate",
        base_dir=tmp_path / "baseline",
        device_id=0,
        env_info={},
        eval_cmd="custom-eval",
    )
    assert result["winner_rule_id"] == "incumbent"

    monkeypatch.setattr(
        apex_edge,
        "_run_custom_eval_cmd",
        lambda *_args, **_kwargs: {
            "status": "inconclusive",
            "measurement_status": "inconclusive",
            "winner_rule_id": "untrusted",
        },
    )
    result = apex_edge.run_ab_verify(
        job={"payload": {"candidate_rule_id": "candidate"}},
        cand_dir=tmp_path / "candidate",
        base_dir=tmp_path / "baseline",
        device_id=0,
        env_info={},
        eval_cmd="custom-eval",
    )
    assert result["winner_rule_id"] is None


def test_default_ab_measures_each_snapshot_without_a_second_baseline(
    monkeypatch, tmp_path
):
    base_dir, cand_dir = tmp_path / "baseline", tmp_path / "candidate"
    for path in (base_dir, cand_dir):
        path.mkdir()
        (path / "build.sh").touch()
        (path / "bench.sh").touch()
    samples = iter((8.0, 4.0, 100.0, 125.0, 3.0, 3.0))
    measured = []

    def run_command(cmd, *, cwd, env, timeout):
        if "bench.sh" not in cmd[-1]:
            return 0, "", "", 0.0
        measured.append((cwd, env["DEVICE_ID"]))
        return 0, f"latency {next(samples)} us", "", 0.0

    monkeypatch.setattr(apex_edge, "_run_cmd_with_capture", run_command)
    monkeypatch.setattr(apex_edge.shutil, "which", lambda _name: "/fake/mssanitizer")

    result = apex_edge.run_ab_verify(
        job={
            "payload": {
                "candidate_rule_id": "candidate",
                "incumbent_rule_id": "incumbent",
                "rounds": 3,
            },
            "rounds": 1,
        },
        base_dir=base_dir,
        cand_dir=cand_dir,
        device_id=2,
        env_info={"npu_smi_available": True},
    )

    assert measured == [(base_dir, "2"), (cand_dir, "2")] * 3
    assert result["status"] == "passed"
    assert result["measurement_status"] == "measured"
    assert result["a_times_us"] == [8.0, 100.0, 3.0]
    assert result["b_times_us"] == [4.0, 125.0, 3.0]
    assert result["speedup_geomean"] == pytest.approx(1.1696)
    assert result["winner_rule_id"] == "candidate"


def test_default_ab_does_not_pair_samples_across_rounds(monkeypatch, tmp_path):
    measured = {"status": "passed", "measurement_status": "measured", "latency_us": 10}
    unconfirmed = {"status": "passed", "latency_us": 9}
    invalid = {**measured, "latency_us": False}
    reports = iter((measured, unconfirmed, invalid, measured))
    monkeypatch.setattr(apex_edge, "run_npu_pipeline", lambda **_kwargs: next(reports))

    result = apex_edge.run_ab_verify(
        job={"payload": {"rounds": 2, "candidate_rule_id": "candidate"}},
        base_dir=tmp_path / "baseline",
        cand_dir=tmp_path / "candidate",
        device_id=0,
        env_info={},
    )

    assert result["status"] == "inconclusive"
    assert result["measurement_status"] == "inconclusive"
    assert result["a_times_us"] == result["b_times_us"] == []
    assert result["winner_rule_id"] is None


def test_no_npu_has_no_measured_latency_or_speedup(tmp_path):
    result = apex_edge.run_npu_pipeline(
        job={"baseline_latency_us": 100}, workdir=tmp_path, device_id=0, env_info={}
    )

    assert result["status"] == result["measurement_status"] == "skipped"
    assert result["latency_us"] is None
    assert result["baseline_latency_us"] is None
    assert result["local_proxy"] is None


@pytest.mark.parametrize("missing_snapshot", ["download_path", "base_snapshot_url"])
def test_ab_dispatch_defers_missing_snapshot_and_reports_attempt(
    monkeypatch, tmp_path, missing_snapshot
):
    client = Mock()
    evaluate = Mock()
    monkeypatch.setattr(apex_edge, "run_ab_verify", evaluate)
    job = {
        "job_id": "ab-job",
        "job_kind": "ab_verify",
        "download_path": "/candidate",
        "base_snapshot_url": "/baseline",
        "node_id": "dispatched-node",
        "dispatch_token": "second-token",
        "dispatch_attempt": 2,
    }
    del job[missing_snapshot]
    apex_edge._execute_npu_job(
        client,
        job,
        device_id=0,
        env_info={},
        eval_cmd="custom-eval",
        mode="local",
        ssh_host=None,
        state_dir=tmp_path,
        node_id="fallback-node",
    )

    evaluate.assert_not_called()
    client.download_file.assert_not_called()
    method, path, report = client.request_json.call_args.args
    assert (method, path) == ("POST", "/api/v1/compute/jobs/ab-job/report")
    assert report["node_id"] == "dispatched-node"
    assert report["attempt_id"] == "second-token"
    assert report["dispatch_attempt"] == 2
    assert report["metrics"]["measurement_status"] == "inconclusive"
    assert report["metrics"]["winner_rule_id"] is None


def test_failed_evaluation_echoes_attempt_and_registered_node(monkeypatch, tmp_path):
    client = Mock()
    evaluate = Mock(side_effect=OSError("device timeout"))
    monkeypatch.setattr(apex_edge, "run_npu_pipeline", evaluate)
    apex_edge._execute_npu_job(
        client,
        {"job_id": "eval-job", "attempt_id": "second-token", "dispatch_attempt": 2},
        device_id=0,
        env_info={},
        eval_cmd=None,
        mode="local",
        ssh_host=None,
        node_id="registered-node",
        state_dir=tmp_path,
    )

    report = client.request_json.call_args.args[2]
    assert report["node_id"] == "registered-node"
    assert report["attempt_id"] == "second-token"
    assert report["dispatch_attempt"] == 2
    assert report["metrics"]["failure_class"] == "infrastructure"
