"""Tests for dual-track probe isolation gates (L1-L5), similarity scanner, edge, and local guards."""

from __future__ import annotations

import importlib.util
import io
import json
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from app.errors import ApiError
from app.platform import (
    commander,
    compute,
    judge,
    probe_isolation,
    skill_engine,
    workflow,
)
from app.platform.models import (
    EvalJob,
    ExperimentRun,
    JudgeSubmission,
    JudgeSubmitter,
    OpConfig,
    OpSnapshot,
    OpState,
)
from app.platform.snapshots import SnapshotStore, make_tarball_from_files
from clients import apex_edge

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCAL_SUBMIT_SYNC_PATH = Path(
    "/Users/coast/Documents/算子比赛/ops-board/scripts/submit_and_sync.py"
)


# ---------------------------------------------------------------------------
# Helpers for zero-DB unit tests
# ---------------------------------------------------------------------------


def _make_kernel_code(
    tag: str, extra_lines: int = 32, *, rename_vars: bool = False
) -> str:
    v_a = "alpha_acc" if not rename_vars else "q_sum_buf"
    v_b = "beta_idx" if not rename_vars else "k_pos_off"
    v_c = "gamma_ptr" if not rename_vars else "m_dst_raw"
    lines = [
        f"// kernel header {tag}",
        f"void RunKernel_{tag}(float* {v_c}, int len) {{",
        f"    float {v_a} = 0.0f;",
    ]
    for i in range(extra_lines):
        lines.append(
            f"    for (int {v_b} = {i}; {v_b} < len; {v_b} += {(i % 7) + 1}) {{ "
            f"{v_a} += {v_c}[{v_b}] * {(i + 1) * 0.25}f; "
            f"if ({v_a} > {(i + 2) * 1.5}f) {{ {v_c}[{v_b}] = {v_a}; }} }}"
        )
    lines.append("}")
    return "\n".join(lines) + "\n"


def _make_in_memory_session(objects: list[object] | None = None):
    """Minimal SQLAlchemy-like session fake supporting get/add/flush/scalar/scalars."""
    store: list[object] = list(objects or [])

    class _ScalarsResult:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    def _matches_model(obj, entity_cls):
        return isinstance(obj, entity_cls)

    class _FakeSession:
        def __init__(self):
            self.added: list[object] = []

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            if getattr(obj, "created_at", None) is None and hasattr(obj, "created_at"):
                obj.created_at = datetime.now(UTC)
            store.append(obj)
            self.added.append(obj)

        def flush(self):
            for obj in store:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid4()

        def refresh(self, _obj):
            pass

        def get(self, entity_cls, key):
            for obj in store:
                if _matches_model(obj, entity_cls) and getattr(obj, "id", None) == key:
                    return obj
            return None

        def _extract_filters(self, stmt):
            entity_cls = stmt.column_descriptions[0]["entity"]
            return entity_cls

        def _filter_items(self, stmt):
            entity_cls = self._extract_filters(stmt)
            items = [o for o in store if _matches_model(o, entity_cls)]
            # Compile simple equality/IN predicates from SQLAlchemy BinaryExpression
            for crit in getattr(stmt, "_where_criteria", ()):
                items = [o for o in items if _eval_crit(o, crit)]
            return items

        def scalar(self, stmt):
            items = self._filter_items(stmt)
            return items[0] if items else None

        def scalars(self, stmt):
            return _ScalarsResult(self._filter_items(stmt))

    def _eval_crit(obj, crit) -> bool:
        try:
            left = getattr(crit, "left", None)
            right = getattr(crit, "right", None)
            op = getattr(crit, "operator", None)
            if left is None or not hasattr(left, "name"):
                return True
            col = left.name
            if not hasattr(obj, col):
                return True
            val = getattr(obj, col)
            op_name = getattr(op, "__name__", "")
            rval = getattr(right, "value", None)
            if op_name == "eq":
                return val == rval
            if op_name == "ne":
                return val != rval
            if op_name == "in_op":
                return val in (rval or ())
            if op_name == "is_not":
                return val is not rval
            if op_name == "is_":
                return val is rval
            if op_name == "lt":
                return val is not None and rval is not None and val < rval
            if op_name == "gt":
                return val is not None and rval is not None and val > rval
        except Exception:
            return True
        return True

    return _FakeSession(), store


# ---------------------------------------------------------------------------
# 1. Pure Unit Tests: Config, Lineage, Patch Size, Similarity Scanner
# ---------------------------------------------------------------------------


def test_probe_isolation_config_defaults_and_legacy_override() -> None:
    default_cfg = probe_isolation.get_probe_isolation_cfg(None)
    assert default_cfg.mode == "strict"
    assert default_cfg.is_strict is True
    assert default_cfg.allow_candidate_to_probe is False
    assert default_cfg.block_candidate_to_probe is True
    assert default_cfg.allow_main_direct_from_local_gate is True
    assert default_cfg.main_direct_require_rho == pytest.approx(0.75)
    assert "ab_verify" not in default_cfg.allowed_probe_kinds

    legacy_op_cfg = OpConfig(
        space_id=uuid4(),
        op_slug="demo",
        display_name="Demo",
        bench_profile_json={
            "probe_isolation": {
                "mode": "legacy",
                "allow_candidate_to_probe": True,
                "probe_shell_rev": 2,
            }
        },
    )
    legacy_cfg = probe_isolation.get_probe_isolation_cfg(legacy_op_cfg)
    assert legacy_cfg.mode == "legacy"
    assert legacy_cfg.is_strict is False
    assert legacy_cfg.block_candidate_to_probe is False
    assert legacy_cfg.probe_shell_rev == 2


def test_count_effective_added_lines_ignores_comments_and_blanks() -> None:
    patch = (
        "--- a/op_kernel/a.cpp\n"
        "+++ b/op_kernel/a.cpp\n"
        "@@ -1,1 +1,8 @@\n"
        "+// comment line\n"
        "+   \n"
        "+/* block\n"
        "+   still comment */\n"
        "+int x = 1;\n"
        "+#include <foo.h>\n"
        "+int y = 2;\n"
    )
    assert probe_isolation.count_effective_added_lines(patch) == 3


def test_whitelist_does_not_allow_cross_slash_fnmatch_bypass() -> None:
    assert probe_isolation.is_scaffold_whitelisted_path("op_host/demo_def.cpp") is True
    assert (
        probe_isolation.is_scaffold_whitelisted_path("pkg/op_host/demo_def.cpp") is True
    )
    # Must NOT bypass via nested path containing `/op_host/`
    assert (
        probe_isolation.is_scaffold_whitelisted_path(
            "op_kernel/fake/op_host/evil_def.cpp"
        )
        is False
    )
    assert (
        probe_isolation.is_core_code_path("op_kernel/fake/op_host/evil_def.cpp") is True
    )
    # Header/template inline files and non-tiling op_host sources are scanned
    assert probe_isolation.is_core_code_path("op_kernel/helper.inl") is True
    assert probe_isolation.is_core_code_path("op_host/demo_helper.cpp") is True


def test_create_baseline_snapshot_probe_shell_blocks_missing_marker_and_main_similarity(
    tmp_path: Path, monkeypatch
) -> None:
    snap_root = tmp_path / "snaps"
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(snap_root))
    store_fs = SnapshotStore(root_dir=snap_root)
    space_id = uuid4()
    op = "03-ctclossv2"

    gold_cpp = _make_kernel_code("gold", 35)
    gold_tar = make_tarball_from_files({"op_kernel/demo.cpp": gold_cpp.encode("utf-8")})
    p_gold, sha_gold = store_fs.save_snapshot(
        str(space_id), op, 5, tarball_bytes=gold_tar
    )
    gold_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=5,
        archive_path=p_gold,
        archive_sha256=sha_gold,
        is_golden=True,
        track="main",
    )
    op_cfg = OpConfig(
        id=uuid4(), space_id=space_id, op_slug=op, display_name="CTCLossV2"
    )
    op_state = OpState(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=5,
        best_snapshot_id=gold_snap.id,
    )
    sess, _ = _make_in_memory_session([gold_snap, op_cfg, op_state])
    monkeypatch.setattr(workflow, "emit_activity", lambda *a, **kw: None)
    monkeypatch.setattr(workflow, "_next_snapshot_rev", lambda *a, **kw: 6)

    # 1. Missing .probe-shell-only marker -> 422 PROBE_SHELL_MARKER_MISSING
    no_marker_tar = make_tarball_from_files({"op_kernel/demo.cpp": b"void Pass() {}\n"})
    with pytest.raises(ApiError) as e_marker:
        workflow.create_baseline_snapshot(
            sess, space_id, op, tarball_bytes=no_marker_tar, track="probe_shell"
        )
    assert e_marker.value.status_code == 422
    assert e_marker.value.code == "PROBE_SHELL_MARKER_MISSING"

    # 2. Has marker, but contains mainline code -> 422 PROBE_SIMILARITY_BLOCKED
    poisoned_tar = make_tarball_from_files(
        {
            "op_kernel/demo.cpp": gold_cpp.encode("utf-8"),
            ".probe-shell-only": b"1\n",
        }
    )
    with pytest.raises(ApiError) as e_sim:
        workflow.create_baseline_snapshot(
            sess, space_id, op, tarball_bytes=poisoned_tar, track="probe_shell"
        )
    assert e_sim.value.status_code == 422
    assert e_sim.value.code == "PROBE_SIMILARITY_BLOCKED"

    # 3. Has marker and clean minimal code -> allowed, does NOT advance base_rev
    clean_tar = make_tarball_from_files(
        {
            "op_kernel/demo.cpp": b"void Pass() { volatile int d = 0; d++; }\n",
            ".probe-shell-only": b"1\n",
        }
    )
    res_ok = workflow.create_baseline_snapshot(
        sess, space_id, op, tarball_bytes=clean_tar, track="probe_shell"
    )
    assert res_ok["track"] == "probe_shell"
    assert res_ok["is_golden"] is False
    assert op_state.base_rev == 5
    assert op_state.best_snapshot_id == gold_snap.id


def test_l5_patch_only_materialization_failure_fails_closed(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    space_id = uuid4()
    op = "03-ctclossv2"

    # Missing base tarball on disk -> patch-only snapshot cannot be materialized
    shell_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=1,
        parent_rev=None,
        archive_path=f"{space_id}/{op}/missing_rev_1.tar.gz",
        archive_sha256="1" * 64,
        is_golden=False,
        track="probe_shell",
        summary="[probe_shell:root]",
    )
    probe_patch_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=2,
        parent_rev=1,
        archive_path=f"{space_id}/{op}/rev_2.patch",
        archive_sha256="2" * 64,
        patch_text="--- a/op_kernel/demo.cpp\n+++ b/op_kernel/demo.cpp\n@@ -1 +1 @@\n-a\n+b\n",
        is_golden=False,
        track="probe_shell",
        summary="[probe_only:shape_bisect]",
    )
    op_cfg = OpConfig(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        display_name="CTCLossV2",
        probe_shell_snapshot_id=shell_snap.id,
        bench_profile_json={
            "probe_isolation": {"mode": "strict", "probe_shell_rev": 1}
        },
    )
    op_state = OpState(id=uuid4(), space_id=space_id, op_slug=op, base_rev=5)
    run = ExperimentRun(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        snapshot_id=probe_patch_snap.id,
        strategy_tag="probe_only:shape_bisect",
        pmu_summary_json={"_probe_only": True},
    )
    sub = JudgeSubmission(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        run_id=run.id,
        action="probe",
        target_kind="probe",
        snapshot_id=probe_patch_snap.id,
        queue_status="queued",
    )
    sess, _ = _make_in_memory_session(
        [shell_snap, probe_patch_snap, op_cfg, op_state, run, sub]
    )
    monkeypatch.setattr(judge, "emit_activity", lambda *a, **kw: None)

    ok, _ = judge._enforce_probe_dispatch_gate(
        sess, space_id, sub, op_cfg, op_state, datetime.now(UTC)
    )
    assert ok is False
    assert sub.queue_status == "canceled"
    assert "PROBE_SIMILARITY_SCAN_ERROR" in sub.error_message


def test_strict_evaluate_auto_promote_requires_local_proxy() -> None:
    space_id = uuid4()
    op = "03-ctclossv2"
    best_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=5,
        archive_sha256="e" * 64,
        is_golden=True,
        track="main",
    )
    op_cfg = OpConfig(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        display_name="CTCLossV2",
        auto_promote_main=True,
        rollback_locked=False,
        daily_reserve_count=1,
        bench_profile_json={
            "probe_isolation": {"mode": "strict", "main_direct_require_rho": 0.75}
        },
    )
    op_state = OpState(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=5,
        best_snapshot_id=best_snap.id,
        corr_rho=0.85,
    )
    main_sub = JudgeSubmitter(
        id=uuid4(),
        space_id=space_id,
        kind="main",
        label="m1",
        status="online",
        daily_used=0,
        daily_limit=10,
    )
    run_low_proxy = ExperimentRun(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=5,
        local_proxy=1.00,
        guard_passed=True,
        accuracy_passed=True,
        sanitizer_passed=True,
        pmu_summary_json={},
    )
    sess, _ = _make_in_memory_session(
        [best_snap, op_cfg, op_state, main_sub, run_low_proxy]
    )
    ok, reasons = judge.evaluate_auto_promote_main(sess, space_id, run_low_proxy)
    assert ok is False
    assert any(r.startswith("insufficient_local_proxy:") for r in reasons)


def test_scan_probe_similarity_blocks_copied_and_renamed_core_code() -> None:
    scaffold = {
        "op_kernel/demo.cpp": "\n".join(
            f"extern int scaffold_line_{i} = {i};" for i in range(40)
        )
        + "\n",
        "op_host/demo_def.cpp": _make_kernel_code("def", 35),
    }
    golden_code = _make_kernel_code("gold", 35, rename_vars=False)
    renamed_probe_code = _make_kernel_code("gold", 35, rename_vars=True)

    # Identical golden code with renamed variables must be BLOCKED
    res_renamed = probe_isolation.scan_probe_similarity(
        {"op_kernel/demo.cpp": scaffold["op_kernel/demo.cpp"] + renamed_probe_code},
        [
            (
                "rev5",
                {"op_kernel/demo.cpp": scaffold["op_kernel/demo.cpp"] + golden_code},
            )
        ],
        common_files=scaffold,
    )
    assert res_renamed["blocked"] is True
    assert res_renamed["containment"] >= 0.35

    # Exact contiguous copy >= 25 lines must be BLOCKED
    res_copy = probe_isolation.scan_probe_similarity(
        {"op_kernel/demo.cpp": scaffold["op_kernel/demo.cpp"] + golden_code},
        [
            (
                "rev5",
                {"op_kernel/demo.cpp": scaffold["op_kernel/demo.cpp"] + golden_code},
            )
        ],
        common_files=scaffold,
    )
    assert res_copy["blocked"] is True
    assert res_copy["max_contiguous_lines"] >= 25

    # Clean scaffold + 5-line delay loop must PASS
    delay_probe = (
        scaffold["op_kernel/demo.cpp"]
        + "\nvolatile int delay_cnt = 0;\nfor (int d = 0; d < 200; ++d) { delay_cnt += d; }\n"
    )
    res_clean = probe_isolation.scan_probe_similarity(
        {"op_kernel/demo.cpp": delay_probe},
        [
            (
                "rev5",
                {"op_kernel/demo.cpp": scaffold["op_kernel/demo.cpp"] + golden_code},
            )
        ],
        common_files=scaffold,
    )
    assert res_clean["blocked"] is False

    # Whitelisted op_host/*_def.cpp must NOT trigger similarity block
    res_wl = probe_isolation.scan_probe_similarity(
        {"op_host/demo_def.cpp": golden_code},
        [("rev5", {"op_host/demo_def.cpp": golden_code})],
        common_files={},
    )
    assert res_wl["blocked"] is False


def test_is_probe_shell_lineage_rejects_golden_best_and_main_track() -> None:
    space_id = uuid4()
    op = "03-ctclossv2"
    shell_root = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=1,
        parent_rev=None,
        archive_sha256="a" * 64,
        is_golden=False,
        track="probe_shell",
        summary="[probe_shell:root] clean shell",
    )
    shell_child = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=2,
        parent_rev=1,
        archive_sha256="b" * 64,
        is_golden=False,
        track="probe_shell",
        summary="[probe_only:shape_bisect] +20ms",
    )
    main_best = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=3,
        parent_rev=None,
        archive_sha256="c" * 64,
        is_golden=True,
        track="main",
        summary="golden",
    )
    forged_on_main = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=4,
        parent_rev=3,
        archive_sha256="d" * 64,
        is_golden=False,
        track="probe_shell",
        summary="[probe_only:shape_bisect] forged",
    )
    op_state = OpState(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=3,
        best_snapshot_id=main_best.id,
        main_best_score=70.0,
    )
    sess, _ = _make_in_memory_session(
        [shell_root, shell_child, main_best, forged_on_main]
    )

    assert probe_isolation.is_probe_shell_lineage(
        sess, space_id, op, shell_child, 1, op_state=op_state
    ) == (True, "ok")
    ok_best, reason_best = probe_isolation.is_probe_shell_lineage(
        sess, space_id, op, main_best, 1, op_state=op_state
    )
    assert not ok_best and "golden" in reason_best
    ok_forged, _ = probe_isolation.is_probe_shell_lineage(
        sess, space_id, op, forged_on_main, 1, op_state=op_state
    )
    assert not ok_forged


# ---------------------------------------------------------------------------
# 2. L1 Interception: enqueue_probe_submission + report_eval_job Main Direct-Lane
# ---------------------------------------------------------------------------


def test_l1_enqueue_probe_submission_blocks_mainline_candidate() -> None:
    space_id = uuid4()
    op_cfg = OpConfig(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        display_name="CTCLossV2",
        bench_profile_json={
            "probe_isolation": {"mode": "strict", "probe_shell_rev": 1}
        },
    )
    run = ExperimentRun(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        strategy_tag="mte2_opt",
        pmu_summary_json={},
    )
    sess, _ = _make_in_memory_session([op_cfg, run])
    with pytest.raises(ApiError) as exc_info:
        judge.enqueue_probe_submission(sess, space_id, run)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "PROBE_ISOLATION_CANDIDATE_FORBIDDEN"


def test_l1_report_eval_job_routes_to_main_direct_never_probe(monkeypatch) -> None:
    space_id = uuid4()
    op = "03-ctclossv2"
    best_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=5,
        archive_sha256="e" * 64,
        is_golden=True,
        track="main",
    )
    cand_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=6,
        parent_rev=5,
        archive_sha256="f" * 64,
        is_golden=False,
        track="main",
    )
    op_cfg = OpConfig(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        display_name="CTCLossV2",
        auto_promote_main=True,
        rollback_locked=False,
        daily_reserve_count=2,
        bench_profile_json={
            "probe_isolation": {"mode": "strict", "main_direct_require_rho": 0.75}
        },
    )
    op_state = OpState(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=5,
        best_snapshot_id=best_snap.id,
        corr_rho=0.82,
        main_best_score=70.0,
    )
    main_sub = JudgeSubmitter(
        id=uuid4(),
        space_id=space_id,
        kind="main",
        label="main-1",
        status="online",
        daily_used=0,
        daily_limit=10,
    )
    run = ExperimentRun(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=5,
        snapshot_id=cand_snap.id,
        strategy_tag="vec_opt_v1",
        pmu_summary_json={},
        decision="pending",
    )
    job = EvalJob(
        id=uuid4(),
        space_id=space_id,
        run_id=run.id,
        status="running",
    )
    sess, store = _make_in_memory_session(
        [best_snap, cand_snap, op_cfg, op_state, main_sub, run, job]
    )
    monkeypatch.setattr(compute, "emit_activity", lambda *a, **kw: None)
    monkeypatch.setattr(commander, "auto_fulfill_directives", lambda *a, **kw: None)
    monkeypatch.setattr(
        compute, "_check_relaxed_lane_eligible", lambda *a, **kw: (False, False, "")
    )

    from material_fixtures import simulated_judge

    simulated_judge(monkeypatch)
    res = compute.report_eval_job(
        sess,
        space_id,
        job.id,
        status="passed",
        metrics={
            "guard_passed": True,
            "accuracy_passed": True,
            "sanitizer_passed": True,
            "measurement_status": "measured",
            "local_proxy": 1.20,
            "baseline_latency_us": 100.0,
            "latency_us": 83.0,
        },
    )
    assert res["decision"] == "queued_main"
    subs = [o for o in store if isinstance(o, JudgeSubmission)]
    assert len([s for s in subs if s.target_kind == "probe"]) == 0
    assert (
        len([s for s in subs if s.target_kind == "main" and s.action == "promote_main"])
        == 1
    )

    # Low correlation -> ready_for_manual_main (still ZERO probe rows!)
    op_state.corr_rho = 0.40
    run2 = ExperimentRun(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=5,
        snapshot_id=cand_snap.id,
        strategy_tag="vec_opt_v2",
        pmu_summary_json={},
        decision="pending",
    )
    job2 = EvalJob(id=uuid4(), space_id=space_id, run_id=run2.id, status="running")
    sess.add(run2)
    sess.add(job2)
    res2 = compute.report_eval_job(
        sess,
        space_id,
        job2.id,
        status="passed",
        metrics={
            "guard_passed": True,
            "accuracy_passed": True,
            "sanitizer_passed": True,
            "measurement_status": "measured",
            "local_proxy": 1.20,
            "baseline_latency_us": 100.0,
            "latency_us": 83.0,
        },
    )
    assert res2["decision"] == "ready_for_manual_main"
    assert (
        len(
            [
                o
                for o in store
                if isinstance(o, JudgeSubmission) and o.target_kind == "probe"
            ]
        )
        == 0
    )


# ---------------------------------------------------------------------------
# 3. L2 Interception: sync_board_for_space leader jump +5.0
# ---------------------------------------------------------------------------


def test_l2_sync_board_leader_jump_does_not_enqueue_reanchor_probe(monkeypatch) -> None:
    space_id = uuid4()
    op = "03-ctclossv2"
    best_id = uuid4()
    op_cfg = OpConfig(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        problem_id="2325",
        display_name="CTCLossV2",
        difficulty_weight=2,
        bench_profile_json={
            "probe_isolation": {"mode": "strict", "probe_shell_rev": 1}
        },
    )
    op_state = OpState(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=5,
        best_snapshot_id=best_id,
        main_best_score=70.0,
        leader_score=80.0,
        leader_score_clean=80.0,
        dossier_json={},
    )
    events: list[str] = []
    sess, store = _make_in_memory_session([op_cfg, op_state])
    monkeypatch.setattr(
        workflow, "emit_activity", lambda *a, **kw: events.append(kw.get("kind", ""))
    )

    workflow.sync_board_for_space(
        sess,
        space_id,
        board_data={
            op: {
                "leader_score": 85.0,
                "leader_score_clean": 85.0,
            }
        },
        overwrite_scores=True,
    )
    assert "op.leader_jumped_notice" in events
    assert "op.leader_jumped_reanchor" not in events
    assert op_state.dossier_json["score_tracking"]["needs_base_reanchor"] is False
    assert [
        o for o in store if isinstance(o, JudgeSubmission) and o.target_kind == "probe"
    ] == []


# ---------------------------------------------------------------------------
# 4. L3 & L4 Interception: submit_probe_only + paired_with_baseline
# ---------------------------------------------------------------------------


def test_l3_l4_submit_probe_only_enforces_shell_lineage_kind_size_and_pairing(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    space_id = uuid4()
    op = "03-ctclossv2"

    shell_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=1,
        parent_rev=None,
        archive_path="",
        archive_sha256="1" * 64,
        is_golden=False,
        track="probe_shell",
        summary="[probe_shell:root] minimal pass",
    )
    main_best = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=5,
        parent_rev=None,
        archive_path="",
        archive_sha256="5" * 64,
        is_golden=True,
        track="main",
        summary="golden v5",
    )
    op_cfg = OpConfig(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        display_name="CTCLossV2",
        probe_shell_snapshot_id=shell_snap.id,
        bench_profile_json={
            "probe_isolation": {
                "mode": "strict",
                "probe_shell_rev": 1,
                "max_probe_added_lines": 120,
            }
        },
    )
    op_state = OpState(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=5,
        best_snapshot_id=main_best.id,
        bench_mode="NORMAL",
    )
    sess, store = _make_in_memory_session([shell_snap, main_best, op_cfg, op_state])
    monkeypatch.setattr(workflow, "emit_activity", lambda *a, **kw: None)
    monkeypatch.setattr(workflow, "_next_snapshot_rev", lambda *a, **kw: 10)
    monkeypatch.setattr(
        "app.platform.probes.reserve_probe",
        lambda *a, **kw: {
            "action": "PROCEED",
            "probe": {
                "id": str(uuid4()),
                "target_signature": kw.get("target_signature", "sig"),
            },
        },
    )

    # L4a: mainline base_rev -> 403 PROBE_MAINLINE_PARENT_FORBIDDEN
    with pytest.raises(ApiError) as e_parent:
        workflow.submit_probe_only(
            sess,
            space_id,
            user_id=None,
            actor_name="tester",
            agent_id="a1",
            op_slug=op,
            base_rev=5,
            probe_kind="shape_bisect",
        )
    assert e_parent.value.status_code == 403
    assert e_parent.value.code == "PROBE_MAINLINE_PARENT_FORBIDDEN"

    # L4b: probe_kind="ab_verify" -> 403 PROBE_KIND_FORBIDDEN
    with pytest.raises(ApiError) as e_kind:
        workflow.submit_probe_only(
            sess,
            space_id,
            user_id=None,
            actor_name="tester",
            agent_id="a1",
            op_slug=op,
            base_rev=1,
            probe_kind="ab_verify",
        )
    assert e_kind.value.status_code == 403
    assert e_kind.value.code == "PROBE_KIND_FORBIDDEN"

    # L4c: >120 added lines -> 422 PROBE_PATCH_TOO_LARGE
    huge_body = "\n".join(f"+int v_{i} = {i};" for i in range(130))
    huge_patch = (
        f"--- /dev/null\n+++ b/op_kernel/probe.cpp\n@@ -0,0 +1,130 @@\n{huge_body}\n"
    )
    with pytest.raises(ApiError) as e_size:
        workflow.submit_probe_only(
            sess,
            space_id,
            user_id=None,
            actor_name="tester",
            agent_id="a1",
            op_slug=op,
            base_rev=1,
            diff_patch=huge_patch,
            probe_kind="hidden_score",
        )
    assert e_size.value.status_code == 422
    assert e_size.value.code == "PROBE_PATCH_TOO_LARGE"

    # L3: paired_with_baseline=True pairs with probe_shell_snap.id (NOT main_best.id!)
    from material_fixtures import simulated_judge

    simulated_judge(monkeypatch)
    explicit_patch = "--- a/probe.h\n+++ b/probe.h\n@@ -1 +1 @@\n-0\n+1\n"
    res_ok = workflow.submit_probe_only(
        sess,
        space_id,
        user_id=None,
        actor_name="tester",
        agent_id="a1",
        op_slug=op,
        base_rev=1,
        diff_patch=explicit_patch,
        probe_kind="shape_bisect",
        paired_with_baseline=True,
    )
    assert res_ok["ok"] is True
    paired_runs = [
        o
        for o in store
        if isinstance(o, ExperimentRun)
        and o.strategy_tag == "probe_only:paired_baseline"
    ]
    assert len(paired_runs) == 1
    assert paired_runs[0].snapshot_id == shell_snap.id
    assert paired_runs[0].snapshot_id != main_best.id


# ---------------------------------------------------------------------------
# 5. L5 Dispatch Final Gate: _enforce_probe_dispatch_gate (lineage + similarity)
# ---------------------------------------------------------------------------


def test_l5_dispatch_gate_blocks_best_snapshot_and_high_similarity_and_allows_clean_shell(
    tmp_path: Path, monkeypatch
) -> None:
    snap_root = tmp_path / "snaps"
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(snap_root))
    store_fs = SnapshotStore(root_dir=snap_root)
    space_id = uuid4()
    op = "03-ctclossv2"

    scaffold_cpp = "\n".join(f"int sc_{i} = {i};" for i in range(10)) + "\n"
    golden_cpp = scaffold_cpp + _make_kernel_code("gold", 35)
    delay_cpp = scaffold_cpp + "volatile int d=0; for(int i=0;i<50;i++){d+=i;}\n"

    shell_tar = make_tarball_from_files(
        {
            "op_kernel/demo.cpp": scaffold_cpp.encode("utf-8"),
            ".probe-shell-only": b"1\n",
        }
    )
    p_shell, sha_shell = store_fs.save_snapshot(
        str(space_id), op, 1, tarball_bytes=shell_tar
    )

    gold_tar = make_tarball_from_files(
        {"op_kernel/demo.cpp": golden_cpp.encode("utf-8")}
    )
    p_gold, sha_gold = store_fs.save_snapshot(
        str(space_id), op, 5, tarball_bytes=gold_tar
    )

    leak_tar = make_tarball_from_files(
        {"op_kernel/demo.cpp": golden_cpp.encode("utf-8"), ".probe-shell-only": b"1\n"}
    )
    p_leak, sha_leak = store_fs.save_snapshot(
        str(space_id), op, 6, tarball_bytes=leak_tar
    )

    clean_tar = make_tarball_from_files(
        {"op_kernel/demo.cpp": delay_cpp.encode("utf-8"), ".probe-shell-only": b"1\n"}
    )
    p_clean, sha_clean = store_fs.save_snapshot(
        str(space_id), op, 7, tarball_bytes=clean_tar
    )

    shell_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=1,
        parent_rev=None,
        archive_path=p_shell,
        archive_sha256=sha_shell,
        is_golden=False,
        track="probe_shell",
        summary="[probe_shell:root]",
    )
    gold_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=5,
        parent_rev=None,
        archive_path=p_gold,
        archive_sha256=sha_gold,
        is_golden=True,
        track="main",
        summary="golden",
    )
    leak_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=6,
        parent_rev=1,
        archive_path=p_leak,
        archive_sha256=sha_leak,
        is_golden=False,
        track="probe_shell",
        summary="[probe_only:shape_bisect] leaked",
    )
    clean_snap = OpSnapshot(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        rev=7,
        parent_rev=1,
        archive_path=p_clean,
        archive_sha256=sha_clean,
        is_golden=False,
        track="probe_shell",
        summary="[probe_only:shape_bisect] +20ms",
    )
    op_cfg = OpConfig(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        display_name="CTCLossV2",
        probe_shell_snapshot_id=shell_snap.id,
        bench_profile_json={
            "probe_isolation": {"mode": "strict", "probe_shell_rev": 1}
        },
    )
    op_state = OpState(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        base_rev=5,
        best_snapshot_id=gold_snap.id,
    )

    run_forged = ExperimentRun(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        snapshot_id=gold_snap.id,
        strategy_tag="probe_only:fake",
        pmu_summary_json={"_probe_only": True},
    )
    sub_forged = JudgeSubmission(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        run_id=run_forged.id,
        action="probe",
        target_kind="probe",
        snapshot_id=gold_snap.id,
        queue_status="queued",
    )
    run_leak = ExperimentRun(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        snapshot_id=leak_snap.id,
        strategy_tag="probe_only:shape_bisect",
        pmu_summary_json={"_probe_only": True},
    )
    sub_leak = JudgeSubmission(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        run_id=run_leak.id,
        action="probe",
        target_kind="probe",
        snapshot_id=leak_snap.id,
        queue_status="queued",
    )
    run_clean = ExperimentRun(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        snapshot_id=clean_snap.id,
        strategy_tag="probe_only:shape_bisect",
        pmu_summary_json={"_probe_only": True},
    )
    sub_clean = JudgeSubmission(
        id=uuid4(),
        space_id=space_id,
        op_slug=op,
        run_id=run_clean.id,
        action="probe",
        target_kind="probe",
        snapshot_id=clean_snap.id,
        queue_status="queued",
    )

    events: list[dict] = []
    sess, _ = _make_in_memory_session(
        [
            shell_snap,
            gold_snap,
            leak_snap,
            clean_snap,
            op_cfg,
            op_state,
            run_forged,
            sub_forged,
            run_leak,
            sub_leak,
            run_clean,
            sub_clean,
        ]
    )
    monkeypatch.setattr(judge, "emit_activity", lambda *a, **kw: events.append(kw))
    now = datetime.now(UTC)

    # Forged best_snapshot_id blocked by Hard Gate A
    ok1, _ = judge._enforce_probe_dispatch_gate(
        sess, space_id, sub_forged, op_cfg, op_state, now
    )
    assert ok1 is False
    assert sub_forged.queue_status == "canceled"
    assert "PROBE_LINEAGE_VIOLATION" in sub_forged.error_message

    # High-similarity code blocked by Hard Gate B
    ok2, _ = judge._enforce_probe_dispatch_gate(
        sess, space_id, sub_leak, op_cfg, op_state, now
    )
    assert ok2 is False
    assert sub_leak.queue_status == "canceled"
    assert "PROBE_SIMILARITY_BLOCKED" in sub_leak.error_message
    assert sum(1 for e in events if e.get("kind") == "judge.probe_leak_blocked") == 2

    # Clean probe_shell + delay loop passes with verification payload
    ok3, meta3 = judge._enforce_probe_dispatch_gate(
        sess, space_id, sub_clean, op_cfg, op_state, now
    )
    assert ok3 is True
    assert meta3["snapshot_track"] == "probe_shell"
    assert meta3["probe_gate_verified"] is True
    assert meta3["probe_shell_rev"] == 1


# ---------------------------------------------------------------------------
# 6. Edge Client, Local Script & Rule Sync Checks
# ---------------------------------------------------------------------------


def test_edge_probe_rejects_unverified_payload_and_missing_marker(
    tmp_path: Path, monkeypatch
) -> None:
    reports: list[dict] = []

    class _FakeClient:
        def request_json(self, method: str, path: str, body=None):
            if path == "/api/v1/judge/channels":
                return {
                    "probe": True,
                    "binding": {
                        "kind": "probe",
                        "label": "probe-test",
                        "account_fingerprint": apex_edge.read_session_metadata(
                            session_file
                        )["account_fingerprint"],
                    },
                }
            reports.append(body)
            return {}

        def download_file(
            self, url: str, dest: Path, expected_sha256: str | None = None
        ):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                data = b"int x = 1;\n"
                info = tarfile.TarInfo("op_kernel/a.cpp")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            dest.write_bytes(buf.getvalue())

    session_file = tmp_path / "session.json"
    session_file.write_text(
        json.dumps(
            {
                "user_id": "synthetic",
                "cookie_expires_at": (
                    datetime.now(UTC) + timedelta(days=1)
                ).isoformat(),
            }
        )
    )

    # Simulate active judge channel in this unit test to exercise Edge's L5 double-check
    monkeypatch.setenv("APEX_EDGE_JUDGE_KIND", "probe")
    row_id, snapshot = str(uuid4()), str(uuid4())

    # Case 1: Missing probe_gate_verified
    apex_edge._execute_judge_job(
        _FakeClient(),
        {"submission_row_id": str(uuid4()), "action": "probe"},
        kind="probe",
        session_path=session_file,
        submit_cmd="echo ok",
    )
    assert len(reports) == 1
    assert reports[0]["status"] == "SUBMIT_ERROR"
    assert "EDGE_PROBE_ISOLATION_REJECTED" in reports[0]["error_message"]

    # Case 2: Has flags, missing .probe-shell-only marker after unpack
    apex_edge._execute_judge_job(
        _FakeClient(),
        {
            "submission_row_id": row_id,
            "target_kind": "probe",
            "action": "probe",
            "snapshot_track": "probe_shell",
            "probe_gate_verified": True,
            "download_path": f"/api/v1/judge/submissions/{row_id}/material/{snapshot}",
            "snapshot_id": snapshot,
            "snapshot_sha256": "a" * 64,
        },
        kind="probe",
        session_path=session_file,
        submit_cmd="echo ok",
    )
    assert len(reports) == 2
    assert "EDGE_PROBE_ISOLATION_REJECTED" in reports[1]["error_message"]
    assert ".probe-shell-only" in reports[1]["error_message"]


def test_local_submit_and_sync_probe_guard(tmp_path: Path) -> None:
    if not LOCAL_SUBMIT_SYNC_PATH.is_file():
        pytest.skip("ops-board/scripts/submit_and_sync.py not present")
    spec = importlib.util.spec_from_file_location(
        "submit_and_sync_mod", LOCAL_SUBMIT_SYNC_PATH
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sess_file = tmp_path / "session.json"
    sess_file.write_text(json.dumps({"user_id": "6ae9b0141dac5d235bac38c2"}))

    ws = tmp_path / "ws"
    main_kernel = ws / "ICT-CANN-OPS" / "03-ctclossv2" / "code" / "op_kernel"
    main_kernel.mkdir(parents=True)
    gold_src = _make_kernel_code("gold", 35)
    (main_kernel / "demo.cpp").write_text(gold_src)

    # 1. Outside probe_shell/ -> blocked
    bad_dir = ws / "other" / "proj"
    bad_dir.mkdir(parents=True)
    ok1, _ = mod.enforce_local_probe_isolation(
        bad_dir, session_path=sess_file, workspace_root=ws
    )
    assert not ok1

    # 2. Inside probe_shell/ without marker -> blocked
    shell_dir = ws / "probe_shell" / "03-ctclossv2"
    (shell_dir / "op_kernel").mkdir(parents=True)
    ok2, _ = mod.enforce_local_probe_isolation(
        shell_dir, session_path=sess_file, workspace_root=ws
    )
    assert not ok2

    # 3. With marker, copied golden file -> blocked
    (shell_dir / ".probe-shell-only").write_text("1\n")
    (shell_dir / "op_kernel" / "demo.cpp").write_text(gold_src)
    ok3, msg3 = mod.enforce_local_probe_isolation(
        shell_dir, session_path=sess_file, workspace_root=ws
    )
    assert not ok3 and "PROBE_SIMILARITY_BLOCKED" in msg3

    # 4. With marker, clean minimal file -> allowed
    (shell_dir / "op_kernel" / "demo.cpp").write_text(
        "void Pass() { volatile int x = 0; x++; }\n"
    )
    ok4, _ = mod.enforce_local_probe_isolation(
        shell_dir, session_path=sess_file, workspace_root=ws
    )
    assert ok4

    # 5. Symlink inside probe_shell/ -> blocked
    link_file = shell_dir / "op_kernel" / "linked.cpp"
    link_file.symlink_to(main_kernel / "demo.cpp")
    ok5, msg5 = mod.enforce_local_probe_isolation(
        shell_dir, session_path=sess_file, workspace_root=ws
    )
    assert not ok5 and "PROBE_SYMLINK_FORBIDDEN" in msg5
    link_file.unlink()

    # 6. Missing user_id in session.json -> fail-closed unless confirm_main_account=True
    empty_sess = tmp_path / "empty_session.json"
    empty_sess.write_text("{}")
    ok6, _ = mod.enforce_local_probe_isolation(
        bad_dir, session_path=empty_sess, workspace_root=ws
    )
    assert not ok6
    ok6_override, _ = mod.enforce_local_probe_isolation(
        bad_dir,
        session_path=empty_sess,
        workspace_root=ws,
        confirm_main_account=True,
    )
    assert ok6_override


def test_contest_kit_bumped_and_commander_block_includes_probe_isolation() -> None:
    assert skill_engine.CONTEST_KIT_VERSION == "2.7.0"
    md, ver = skill_engine.read_contest_kit_markdown()
    assert ver == "2.7.0"
    assert "probe_shell_rev" in md
    assert "直通主号" in md
    assert "AutoContiguous" in md
    assert "IgnoreContiguous" in md

    op_cfg = OpConfig(
        id=uuid4(),
        space_id=uuid4(),
        op_slug="03-ctclossv2",
        display_name="CTCLossV2",
        bench_profile_json={
            "probe_isolation": {"mode": "strict", "probe_shell_rev": 3}
        },
    )
    blk = probe_isolation.format_commander_probe_isolation(op_cfg, compact=False)
    assert blk["mode"] == "strict"
    assert blk["probe_shell_rev"] == 3
    assert "rule_summary" in blk


@pytest.mark.parametrize(
    ("statement", "blocked", "hint"),
    [
        ('this->Input("x").IgnoreContiguous();', True, False),
        ('Input ("x") . IgnoreContiguous ();', True, False),
        ('this -> Output("y") /* note */ .\n IgnoreContiguous();', True, False),
        ('Input("x").AutoContiguous ();', False, True),
        ('Input("x"); // .IgnoreContiguous()', False, False),
        ('Input("x"); log(".IgnoreContiguous()");', False, False),
        ('Input("x"); log(R"msg(" .IgnoreContiguous() ")msg");', False, False),
    ],
)
def test_op_def_contiguous_gate(tmp_path, statement, blocked, hint):
    import runpy

    guard = runpy.run_path(
        str(REPO_ROOT / "skills/ascendc-op-contest-kit/scripts/guard_check.py")
    )
    (tmp_path / "example_def.cpp").write_text(
        "class Example : public OpDef { void setup() {" + statement + "} };"
    )
    errors, warnings = guard["check_redlines"](tmp_path)
    assert any("IGNORE_CONTIGUOUS_BAN" in x for x in errors) == blocked
    assert any("AUTO_CONTIGUOUS_OVERHEAD" in x for x in warnings) == hint
