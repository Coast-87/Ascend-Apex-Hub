"""C01-C03: Deterministic A/B material gate, main diagnostic approval/recovery, H10 synergy, and C03 audit tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_probe_protocol import env as env

from app.platform import workflow
from app.platform.models import OpConfig, OpSnapshot, OpState
from app.platform.snapshots import SnapshotStore, make_tarball_from_files

EVAL_URL = "/api/v1/probe-governance/gate/evaluate"
AUDIT_URL = "/api/v1/probe-governance/gate/audits"
FUTURE = "2035-01-01T00:00:00Z"
PAST = "2020-01-01T00:00:00Z"


def _kernel_lines(tag: str, count: int = 35) -> str:
    body = [f"// proprietary {tag}", f"void MainKernel_{tag}(float* dst, int n) {{"]
    for i in range(count):
        body.append(
            f"    for (int idx = {i}; idx < n; idx += {(i % 5) + 1}) {{ "
            f"dst[idx] = dst[idx] * {(i + 1) * 0.125}f + {i}.0f; }}"
        )
    body.append("}")
    return "\n".join(body) + "\n"


@pytest.fixture
def gate_scenario(env, tmp_path, monkeypatch):
    c, _, h, engine, space, runner, _ = env
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    storage = SnapshotStore()
    op = "01-concatd"

    main_code = _kernel_lines("secret_v4")
    shell_code = "// minimal independent reference\nvoid ProbeKernel(float* x, int n) { if (n > 0) x[0] = 0.0f; }\n"

    with Session(engine) as db, db.begin():
        workflow.ensure_default_ops(db, space)
        main_tar = make_tarball_from_files(
            {"op_kernel/main.cpp": main_code.encode("utf-8")}
        )
        main_path, main_sha = storage.save_snapshot(
            str(space), op, 1, tarball_bytes=main_tar
        )
        main_snap = OpSnapshot(
            space_id=space,
            op_slug=op,
            rev=1,
            track="main",
            is_golden=True,
            archive_path=main_path,
            archive_sha256=main_sha,
            patch_text="",
        )
        shell_tar = make_tarball_from_files(
            {
                ".probe-shell-only": b"probe-shell\n",
                "op_kernel/probe.cpp": shell_code.encode("utf-8"),
            }
        )
        shell_path, shell_sha = storage.save_snapshot(
            str(space), op, 2, tarball_bytes=shell_tar
        )
        shell_snap = OpSnapshot(
            space_id=space,
            op_slug=op,
            rev=2,
            track="probe_shell",
            is_golden=False,
            archive_path=shell_path,
            archive_sha256=shell_sha,
            patch_text="",
        )
        db.add_all([main_snap, shell_snap])
        db.flush()

        st = db.scalar(
            select(OpState).where(OpState.space_id == space, OpState.op_slug == op)
        )
        st.best_snapshot_id = main_snap.id
        st.base_rev = 1
        cfg = db.scalar(
            select(OpConfig).where(OpConfig.space_id == space, OpConfig.op_slug == op)
        )
        cfg.probe_shell_snapshot_id = shell_snap.id
        cfg.bench_profile_json = {
            **(cfg.bench_profile_json or {}),
            "probe_isolation": {"mode": "strict", "probe_shell_rev": 2},
        }
        return {
            "client": c,
            "h": h,
            "engine": engine,
            "space": space,
            "runner": runner,
            "op": op,
            "main_snap_id": str(main_snap.id),
            "shell_snap_id": str(shell_snap.id),
            "main_code": main_code,
        }


def test_c01_same_bisection_problem_class_b_vs_class_a(gate_scenario):
    s = gate_scenario
    c, h, op = s["client"], s["h"], s["op"]

    # 1. Same P1 shape_bisect on independent probe_shell -> Class B / ALLOW_PROBE_B (external still 0!)
    r_b = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": s["shell_snap_id"],
        },
    )
    assert r_b.status_code == 200, r_b.text
    b = r_b.json()
    assert b["material_class"] == "B"
    assert b["gate_decision"] == "ALLOW_PROBE_B"
    assert b["lineage_proof"]["has_probe_marker"] is True
    assert b["lineage_proof"]["artifact_manifest_sha256"]
    assert b["external_enabled"] is False
    assert b["external_budget"] == 0

    # 2. Same P1 shape_bisect using optimized main parent -> Class A / DENY on probe channel!
    r_a = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": s["main_snap_id"],
        },
    )
    assert r_a.status_code == 200, r_a.text
    a = r_a.json()
    assert a["material_class"] == "A"
    assert a["gate_decision"] == "DENY"
    assert "A_CLASS_FORBIDDEN_ON_PROBE_CHANNEL" in a["rules_triggered"]

    # 3. Disguised probe_shell carrying copied main kernel via file_overrides -> SIMILARITY_EXCEEDED -> Class A / DENY!
    r_sim = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": s["shell_snap_id"],
            "file_overrides": {"op_kernel/probe.cpp": s["main_code"]},
        },
    )
    assert r_sim.status_code == 200
    sim = r_sim.json()
    assert sim["material_class"] == "A"
    assert sim["gate_decision"] == "DENY"
    assert "SIMILARITY_EXCEEDED" in sim["rules_triggered"]

    # 4. Independent probe_shell paired with main baseline -> inherits Class A / DENY!
    r_pair = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": s["shell_snap_id"],
            "paired_with_main_baseline": True,
        },
    )
    assert r_pair.status_code == 200
    assert r_pair.json()["material_class"] == "A"
    assert "PAIRED_MAIN_CONTAMINATION" in r_pair.json()["rules_triggered"]

    # 5. Missing/unknown snapshot -> UNKNOWN / HOLD_UNKNOWN
    r_unk = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": str(uuid4()),
        },
    )
    assert r_unk.status_code == 200
    assert r_unk.json()["material_class"] == "UNKNOWN"
    assert r_unk.json()["gate_decision"] == "HOLD_UNKNOWN"

    # 6. Caller cannot inject self-claimed material_class (extra="forbid" -> 422)
    r_forbid = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "material_class": "B",
            "snapshot_id": s["main_snap_id"],
        },
    )
    assert r_forbid.status_code == 422


def test_c02_c03_main_diagnostic_approval_recovery_h10_and_audit(gate_scenario):
    s = gate_scenario
    c, h, op = s["client"], s["h"], s["op"]

    # 1. P4 diagnostic on main without confirmation / overwrite / recovery budget -> HOLD_UNKNOWN
    r_hold = c.post(
        EVAL_URL,
        headers=h(0),
        json={
            "op_slug": op,
            "problem_type": "P4",
            "probe_kind": "ab_verify",
            "account_purpose": "main_diagnostic",
            "snapshot_id": s["main_snap_id"],
            "overwrite_impact": "overwrites_latest_with_recovery",
            "diagnostic_budget": 1,
            "recovery_budget": 0,
        },
    )
    assert r_hold.status_code == 200
    hold = r_hold.json()
    assert hold["material_class"] == "A"
    assert hold["gate_decision"] == "HOLD_UNKNOWN"
    assert "HUMAN_CONFIRMATION_REQUIRED" in hold["missing_items"]
    assert "MISSING_RECOVERY_BUDGET" in hold["missing_items"]
    assert "MAIN_DIAGNOSTIC_APPROVAL_REQUIRED" in hold["missing_items"]

    # 2. P4 diagnostic with full confirmation, non-expired auth, overwrite & recovery budget -> ROUTE_MAIN_A
    r_ok = c.post(
        EVAL_URL,
        headers=h(0),
        json={
            "op_slug": op,
            "problem_type": "P4",
            "probe_kind": "ab_verify",
            "account_purpose": "main_diagnostic",
            "snapshot_id": s["main_snap_id"],
            "overwrite_impact": "overwrites_latest_with_recovery",
            "human_confirmed": True,
            "diagnostic_budget": 2,
            "recovery_budget": 1,
            "recovery_target_rev": 1,
            "authorization_ref": "diag-auth-001",
            "expires_at": FUTURE,
        },
    )
    assert r_ok.status_code == 200
    ok = r_ok.json()
    assert ok["material_class"] == "A"
    assert ok["gate_decision"] == "ROUTE_MAIN_A"
    assert ok["isolate_from_promote_main"] is True
    assert ok["exclude_from_scoring_calibration"] is True
    assert ok["external_budget"] == 0

    # 3. C03 audit ledger: non-maintainer gets 403; maintainer sees redacted audit without source text
    assert c.get(AUDIT_URL, headers=h(1)).status_code == 403
    aud = c.get(AUDIT_URL, headers=h(0))
    assert aud.status_code == 200
    body = aud.json()
    assert len(body["items"]) >= 2
    assert "MainKernel_secret_v4" not in json.dumps(body, ensure_ascii=False)
    decisions = {item["gate_decision"] for item in body["items"]}
    assert {"HOLD_UNKNOWN", "ROUTE_MAIN_A"} <= decisions

    # Cross-space isolation: actor 2 in other space cannot see space 1's gate audits
    other_aud = c.get(AUDIT_URL, headers=h(2)).json()
    assert other_aud["items"] == []

    # 4. H10 synergy: downgrade runner to `information` role -> blocked 403 from gate evaluate too
    policy_path = Path(os.environ["APEX_MATERIAL_POLICY_FILE"])
    pdata = json.loads(policy_path.read_text())
    pdata[str(s["space"])]["subjects"][s["runner"]]["role"] = "information"
    policy_path.write_text(json.dumps(pdata))
    assert (
        c.post(
            EVAL_URL,
            headers=h(1),
            json={"op_slug": op, "snapshot_id": s["shell_snap_id"]},
        ).status_code
        == 403
    )


def test_c01_c03_hardening_patch_child_launder_auth_and_audit(gate_scenario):
    s = gate_scenario
    c, h, engine, space, op = (
        s["client"],
        s["h"],
        s["engine"],
        s["space"],
        s["op"],
    )
    storage = SnapshotStore()

    # Create a clean patch-based probe_shell child (rev=3) AND a contaminated child (rev=4)
    clean_patch = (
        "--- a/op_kernel/probe.cpp\n"
        "+++ b/op_kernel/probe.cpp\n"
        "@@ -1,2 +1,3 @@\n"
        " // minimal independent reference\n"
        "+// bisect bound check\n"
        " void ProbeKernel(float* x, int n) { if (n > 0) x[0] = 0.0f; }\n"
    )
    leak_lines = "\n".join(f"+{ln}" for ln in s["main_code"].splitlines())
    leak_patch = (
        "--- /dev/null\n"
        "+++ b/op_kernel/leaked.cpp\n"
        f"@@ -0,0 +1,{len(s['main_code'].splitlines())} @@\n"
        f"{leak_lines}\n"
    )
    with Session(engine) as db, db.begin():
        p3, sha3 = storage.save_snapshot(str(space), op, 3, patch_text=clean_patch)
        child_clean = OpSnapshot(
            space_id=space,
            op_slug=op,
            rev=3,
            parent_rev=2,
            track="probe_shell",
            is_golden=False,
            archive_path=p3,
            archive_sha256=sha3,
            patch_text=clean_patch,
        )
        p4, sha4 = storage.save_snapshot(str(space), op, 4, patch_text=leak_patch)
        child_leak = OpSnapshot(
            space_id=space,
            op_slug=op,
            rev=4,
            parent_rev=2,
            track="probe_shell",
            is_golden=False,
            archive_path=p4,
            archive_sha256=sha4,
            patch_text=leak_patch,
        )
        db.add_all([child_clean, child_leak])
        db.flush()
        child_clean_id = str(child_clean.id)
        child_leak_id = str(child_leak.id)

    # 1. Patch-based probe_shell child resolves base tarball marker via fetch_materialization_meta -> Class B
    #    Also confirm dead `record_audit` field is rejected (extra="forbid" -> 422), audit is always forced.
    assert (
        c.post(
            EVAL_URL,
            headers=h(1),
            json={
                "op_slug": op,
                "snapshot_id": child_clean_id,
                "record_audit": False,
            },
        ).status_code
        == 422
    )
    r_child = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": child_clean_id,
        },
    )
    assert r_child.status_code == 200, r_child.text
    child_data = r_child.json()
    assert child_data["material_class"] == "B"
    assert child_data["gate_decision"] == "ALLOW_PROBE_B"
    assert child_data["lineage_proof"]["has_probe_marker"] is True
    assert child_data.get("audit_id")

    # Verify audit row was persisted despite record_audit=False and SQL op_slug filter works
    aud_op = c.get(f"{AUDIT_URL}?op_slug={op}", headers=h(0)).json()
    assert any(it["audit_id"] == child_data["audit_id"] for it in aud_op["items"])
    aud_other = c.get(f"{AUDIT_URL}?op_slug=99-nonexistent", headers=h(0)).json()
    assert aud_other["items"] == []

    # 2. Spoofing .probe-shell-only via file_overrides on main snapshot -> STILL missing marker / Class A DENY
    r_spoof = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": s["main_snap_id"],
            "file_overrides": {".probe-shell-only": "fake\n"},
        },
    )
    assert r_spoof.status_code == 200
    assert r_spoof.json()["lineage_proof"]["has_probe_marker"] is False
    assert "MISSING_PROBE_MARKER" in r_spoof.json()["rules_triggered"]
    assert r_spoof.json()["gate_decision"] == "DENY"

    # 3. Laundering contaminated child snapshot by blanking leaked file via file_overrides -> STILL SIMILARITY_EXCEEDED
    r_launder = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": child_leak_id,
            "file_overrides": {"op_kernel/leaked.cpp": "// cleared\n"},
        },
    )
    assert r_launder.status_code == 200
    assert r_launder.json()["material_class"] == "A"
    assert r_launder.json()["gate_decision"] == "DENY"
    assert "SIMILARITY_EXCEEDED" in r_launder.json()["rules_triggered"]

    # 4. Oversized file_overrides (>120 lines) triggers PATCH_TOO_LARGE -> Class A DENY
    big_code = "\n".join(f"int unique_probe_var_{i} = {i} * 3 + 7;" for i in range(135))
    r_big = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": s["shell_snap_id"],
            "file_overrides": {"op_kernel/probe.cpp": big_code},
        },
    )
    assert r_big.status_code == 200
    assert r_big.json()["material_class"] == "A"
    assert "PATCH_TOO_LARGE" in r_big.json()["rules_triggered"]
    assert r_big.json()["gate_decision"] == "DENY"

    # 5. Path traversal, too many overrides, and invalid unified diff -> 422
    assert (
        c.post(
            EVAL_URL,
            headers=h(1),
            json={
                "op_slug": op,
                "snapshot_id": s["shell_snap_id"],
                "file_overrides": {"../escape.cpp": "x"},
            },
        ).status_code
        == 422
    )
    assert (
        c.post(
            EVAL_URL,
            headers=h(1),
            json={
                "op_slug": op,
                "snapshot_id": s["shell_snap_id"],
                "file_overrides": {f"f{i}.cpp": "int a=1;" for i in range(33)},
            },
        ).status_code
        == 422
    )
    assert (
        c.post(
            EVAL_URL,
            headers=h(1),
            json={
                "op_slug": op,
                "snapshot_id": s["shell_snap_id"],
                "diff_patch": "not a unified diff at all",
            },
        ).status_code
        == 422
    )

    # 6. P3 classified as Class A; probe_read_only denies even Class B code submission
    r_p3 = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P3",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_b_candidate",
            "snapshot_id": s["shell_snap_id"],
        },
    )
    assert r_p3.status_code == 200
    assert r_p3.json()["material_class"] == "A"
    assert r_p3.json()["gate_decision"] == "DENY"

    r_ro = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P1",
            "probe_kind": "shape_bisect",
            "account_purpose": "probe_read_only",
            "snapshot_id": s["shell_snap_id"],
        },
    )
    assert r_ro.status_code == 200
    assert r_ro.json()["material_class"] == "B"
    assert r_ro.json()["gate_decision"] == "DENY"
    assert "READ_ONLY_ACCOUNT_FORBIDS_CODE_SUBMISSION" in r_ro.json()["rules_triggered"]

    # 7. Non-maintainer Contributor cannot self-approve main_diagnostic
    r_non_maint = c.post(
        EVAL_URL,
        headers=h(1),
        json={
            "op_slug": op,
            "problem_type": "P4",
            "probe_kind": "ab_verify",
            "account_purpose": "main_diagnostic",
            "snapshot_id": s["main_snap_id"],
            "overwrite_impact": "no_overwrite",
            "human_confirmed": True,
            "diagnostic_budget": 1,
            "authorization_ref": "self-auth",
            "expires_at": FUTURE,
        },
    )
    assert r_non_maint.status_code == 200
    assert r_non_maint.json()["gate_decision"] == "HOLD_UNKNOWN"
    assert "MAINTAINER_APPROVAL_REQUIRED" in r_non_maint.json()["missing_items"]

    # 8. Missing golden recovery snapshot under overwrites_latest_with_recovery -> HOLD_UNKNOWN
    with Session(engine) as db, db.begin():
        st = db.scalar(
            select(OpState).where(OpState.space_id == space, OpState.op_slug == op)
        )
        st.best_snapshot_id = None
    r_no_best = c.post(
        EVAL_URL,
        headers=h(0),
        json={
            "op_slug": op,
            "problem_type": "P4",
            "probe_kind": "ab_verify",
            "account_purpose": "main_diagnostic",
            "snapshot_id": s["main_snap_id"],
            "overwrite_impact": "overwrites_latest_with_recovery",
            "human_confirmed": True,
            "diagnostic_budget": 1,
            "recovery_budget": 1,
            "recovery_target_rev": 1,
            "authorization_ref": "diag-auth-002",
            "expires_at": FUTURE,
        },
    )
    assert r_no_best.status_code == 200
    assert r_no_best.json()["gate_decision"] == "HOLD_UNKNOWN"
    assert "MISSING_GOLDEN_RECOVERY_SNAPSHOT" in r_no_best.json()["missing_items"]


def test_c01_c03_four_enforcement_paths_scoring_and_governance_ui(gate_scenario):
    """Verify all 4 hard enforcement paths (plans, submit_probe_only, main_diagnostic/promote/scoring, L5) + Web API."""
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from app.errors import ApiError
    from app.platform import judge, probe_plans, workflow
    from app.platform.models import ExperimentRun, JudgeSubmission, OpSnapshot
    from app.platform.research import scoring

    s = gate_scenario
    c, h, engine, space, op = (
        s["client"],
        s["h"],
        s["engine"],
        s["space"],
        s["op"],
    )
    main_diag_url = "/api/v1/probe-governance/main-diagnostic/submit"

    # --- Path 3: main-diagnostic/submit hard gate + promote_main & scoring isolation ---
    # 3a0. Non-maintainer Contributor gets 403 on main-diagnostic/submit!
    assert (
        c.post(
            main_diag_url,
            headers=h(1),
            json={
                "op_slug": op,
                "problem_type": "P4",
                "probe_kind": "ab_verify",
                "snapshot_id": s["main_snap_id"],
            },
        ).status_code
        == 403
    )

    # 3a. Missing prerequisites -> 409 MAIN_DIAGNOSTIC_HOLD_UNKNOWN AND rejection audit survives rollback!
    before_audits = len(
        c.get(f"{AUDIT_URL}?op_slug={op}", headers=h(0)).json()["items"]
    )
    r_bad_diag = c.post(
        main_diag_url,
        headers=h(0),
        json={
            "op_slug": op,
            "problem_type": "P4",
            "probe_kind": "ab_verify",
            "snapshot_id": s["main_snap_id"],
            "overwrite_impact": "overwrites_latest_with_recovery",
            "diagnostic_budget": 1,
            "recovery_budget": 0,
        },
    )
    assert r_bad_diag.status_code == 409, r_bad_diag.text
    assert r_bad_diag.json()["code"] == "MAIN_DIAGNOSTIC_HOLD_UNKNOWN"
    after_audits = len(c.get(f"{AUDIT_URL}?op_slug={op}", headers=h(0)).json()["items"])
    assert after_audits > before_audits

    # 3b. Complete 5 prerequisites -> 200, isolated ExperimentRun created, external_dispatched=False
    good_diag_payload = {
        "op_slug": op,
        "problem_type": "P4",
        "probe_kind": "ab_verify",
        "snapshot_id": s["main_snap_id"],
        "hypothesis": "P4 feasibility ablation on main",
        "overwrite_impact": "overwrites_latest_with_recovery",
        "human_confirmed": True,
        "diagnostic_budget": 2,
        "recovery_budget": 1,
        "recovery_target_rev": 1,
        "authorization_ref": "diag-submit-001",
        "expires_at": FUTURE,
    }
    r_good_diag = c.post(main_diag_url, headers=h(0), json=good_diag_payload)
    assert r_good_diag.status_code == 200, r_good_diag.text
    diag_body = r_good_diag.json()
    assert diag_body["decision"] == "main_diagnostic_review"
    assert diag_body["external_dispatched"] is False
    assert diag_body["gate"]["gate_decision"] == "ROUTE_MAIN_A"
    assert diag_body["gate"]["isolate_from_promote_main"] is True
    assert diag_body["gate"]["exclude_from_scoring_calibration"] is True

    # 3b2. Replaying the same single-use authorization_ref -> 409 AUTHORIZATION_REF_ALREADY_USED
    r_replay = c.post(main_diag_url, headers=h(0), json=good_diag_payload)
    assert r_replay.status_code == 409, r_replay.text
    assert r_replay.json()["code"] == "AUTHORIZATION_REF_ALREADY_USED"

    # 3c. judge.evaluate_auto_promote_main hard-blocks main_diagnostic run from promoting!
    with Session(engine) as db:
        diag_run = db.get(ExperimentRun, UUID(diag_body["run_id"]))
        assert diag_run is not None
        ok_prom, prom_reasons = judge.evaluate_auto_promote_main(db, space, diag_run)
        assert ok_prom is False
        assert "main_diagnostic_isolated_from_promote_main" in prom_reasons

        # --- Path 4: L5 _enforce_probe_dispatch_gate rejects main_diagnostic run AND missing marker ---
        sub_diag = JudgeSubmission(
            space_id=space,
            op_slug=op,
            run_id=diag_run.id,
            action="probe",
            target_kind="probe",
            snapshot_id=UUID(s["shell_snap_id"]),
            queue_status="queued",
        )
        db.add(sub_diag)
        db.flush()
        op_cfg = db.scalar(
            select(OpConfig).where(OpConfig.space_id == space, OpConfig.op_slug == op)
        )
        op_state = db.scalar(
            select(OpState).where(OpState.space_id == space, OpState.op_slug == op)
        )
        allowed_diag, _ = judge._enforce_probe_dispatch_gate(
            db, space, sub_diag, op_cfg, op_state, datetime.now(UTC)
        )
        assert allowed_diag is False
        assert "main_diagnostic_forbidden_on_probe_channel" in sub_diag.error_message

        # Tarball on probe_shell track WITHOUT .probe-shell-only marker -> blocked at L5!
        storage = SnapshotStore()
        no_marker_tar = make_tarball_from_files(
            {"op_kernel/probe.cpp": b"void ProbeKernel(float* x, int n) {}\n"}
        )
        nm_path, nm_sha = storage.save_snapshot(
            str(space), op, 9, tarball_bytes=no_marker_tar
        )
        nm_snap = OpSnapshot(
            space_id=space,
            op_slug=op,
            rev=9,
            parent_rev=2,
            track="probe_shell",
            is_golden=False,
            archive_path=nm_path,
            archive_sha256=nm_sha,
            patch_text="",
        )
        db.add(nm_snap)
        db.flush()
        probe_run = ExperimentRun(
            space_id=space,
            op_slug=op,
            level="L1",
            base_rev=2,
            snapshot_id=nm_snap.id,
            author_name="tester",
            agent_id="a1",
            hypothesis="probe",
            strategy_tag="probe_only:shape_bisect",
            diff_patch="",
            pmu_summary_json={"_probe_only": True},
            decision="queued_probe",
            next_action="continue",
        )
        db.add(probe_run)
        db.flush()
        sub_nm = JudgeSubmission(
            space_id=space,
            op_slug=op,
            run_id=probe_run.id,
            action="probe",
            target_kind="probe",
            snapshot_id=nm_snap.id,
            queue_status="queued",
        )
        db.add(sub_nm)
        db.flush()
        allowed_nm, _ = judge._enforce_probe_dispatch_gate(
            db, space, sub_nm, op_cfg, op_state, datetime.now(UTC)
        )
        assert allowed_nm is False
        assert "missing_probe_marker" in sub_nm.error_message

        # --- Path 2: workflow.submit_probe_only rejects P4 & probe_read_only ---
        with pytest.raises(ApiError) as e_p4:
            workflow.submit_probe_only(
                db,
                space,
                user_id=None,
                actor_name="tester",
                agent_id="a1",
                op_slug=op,
                base_rev=2,
                probe_kind="shape_bisect",
                problem_type="P4",
                diff_patch="--- a/op_kernel/probe.cpp\n+++ b/op_kernel/probe.cpp\n@@ -1 +1 @@\n-a\n+b\n",
            )
        assert e_p4.value.status_code == 403
        assert e_p4.value.code == "PROBE_PROBLEM_TYPE_FORBIDDEN"

        with pytest.raises(ApiError) as e_ro:
            workflow.submit_probe_only(
                db,
                space,
                user_id=None,
                actor_name="tester",
                agent_id="a1",
                op_slug=op,
                base_rev=2,
                probe_kind="shape_bisect",
                problem_type="P1",
                account_purpose="probe_read_only",
                diff_patch="--- a/op_kernel/probe.cpp\n+++ b/op_kernel/probe.cpp\n@@ -1 +1 @@\n-a\n+b\n",
            )
        assert e_ro.value.status_code == 403
        assert e_ro.value.code == "READ_ONLY_ACCOUNT_FORBIDS_CODE_SUBMISSION"

    # --- Path 3d: research.scoring excludes diagnostic rows from feedback, calibrate, backtest ---
    fb = scoring.feedback(
        {
            "delta_estimate": 1.0,
            "score_estimate": 80.0,
            "exclude_from_scoring_calibration": True,
        },
        81.0,
        80.0,
    )
    assert fb["status"] == "不可计算"
    base_row = {
        "op_slug": op,
        "architecture": "a2",
        "period": "p1",
        "panel_hash": "ph",
        "window": "w1",
        "model_version": "m1",
        "available_at": "2026-01-01T00:00:00Z",
        "data_cutoff": "2026-01-02T00:00:00Z",
        "delta_estimate": 1.0,
        "actual_delta": 1.0,
    }
    diag_rows = [
        {
            **base_row,
            "baseline_hash": f"b{i}",
            "candidate_hash": f"c{i}",
            "submission_type": "diagnostic",
        }
        for i in range(4)
    ]
    assert (
        scoring.calibrate(diag_rows, {**base_row, "candidate_hash": "target"})["status"]
        == "不可计算"
    )
    assert scoring.backtest(diag_rows)["status"] == "不可计算"

    # --- Path 1: real /api/v1/command-center/probe-protocol save -> permit -> request full cycle ---
    proto_url = "/api/v1/command-center/probe-protocol"
    base_now = probe_plans.utcnow()
    deadline = (base_now + timedelta(days=2)).isoformat()
    permit_exp = (base_now + timedelta(days=1)).isoformat()

    # 1a. Class A main snapshot on probe_b_candidate -> permit HARD-BLOCKS 403 PROBE_GATE_DENY
    bad_task_id = uuid4().hex
    save_bad = {
        "action": "save",
        "protocol_version": "2",
        "task_id": bad_task_id,
        "revision": 1,
        "brief": {
            "scope": {
                "platform": "test",
                "competition_id": "c1",
                "problem_id": "p1",
                "op_slug": op,
            },
            "task_kind": "REQUEST_PROBE",
            "probe_kind": "shape_bisect",
            "target_signature": "sig-gate-bad",
            "goal": "bisect",
            "baseline": "rev1",
            "abort_rule": "stop",
            "acceptance_rule": "accept",
            "deadline": deadline,
            "questions": [
                {
                    "question_id": "q1",
                    "problem_type": "P1",
                    "subject": "s",
                    "attribute": "a",
                    "condition": "c",
                    "decision": "d",
                }
            ],
            "task_limit": 2,
        },
        "plan": {
            "plan_id": f"plan-{bad_task_id}",
            "revision": 1,
            "skill_version": "1.0.0",
            "execution_mode": "device_measurement",
            "hypothesis": "h",
            "observable": "o",
            "control": "c",
            "error_requirement": "e",
            "expected_cost": 1,
            "required_capabilities": ["probe_runner"],
            "environment": "env1",
            "window": "w1",
            "material_ref": "mat1",
            "route_ref": "route1",
            "authorization_ref": f"auth-bad-{bad_task_id}",
            "account_purpose": "probe_b_candidate",
            "gate_snapshot_id": s["main_snap_id"],  # Class A main snapshot!
        },
    }
    r_sb = c.post(proto_url, headers=h(0), json=save_bad)
    assert r_sb.status_code == 200, r_sb.text
    r_perm_bad = c.post(
        proto_url,
        headers=h(0),
        json={
            "action": "permit",
            "protocol_version": "2",
            "task_id": bad_task_id,
            "revision": 1,
            "actor_id": s["runner"],
            "role": "runner",
            "capabilities": ["probe_runner"],
            "account_ref": "acct-1",
            "authorization_ref": f"auth-bad-{bad_task_id}",
            "expires_at": permit_exp,
            "purposes": ["primary"],
            "variants": ["v1"],
            "limits": {"space": 5, "account": 5, "operator": 5, "plan": 2},
        },
    )
    assert r_perm_bad.status_code == 403, r_perm_bad.text
    assert r_perm_bad.json()["code"] == "PROBE_GATE_DENY"

    # 1b. Valid main_diagnostic plan -> maintainer permit -> non-maintainer runner request succeeds!
    ok_task_id = uuid4().hex
    save_ok = {
        **save_bad,
        "task_id": ok_task_id,
        "brief": {
            **save_bad["brief"],
            "probe_kind": "ab_verify",
            "target_signature": "sig-gate-ok",
            "questions": [
                {
                    "question_id": "q4",
                    "problem_type": "P4",
                    "subject": "s",
                    "attribute": "a",
                    "condition": "c",
                    "decision": "d",
                }
            ],
        },
        "plan": {
            **save_bad["plan"],
            "plan_id": f"plan-{ok_task_id}",
            "authorization_ref": f"auth-ok-{ok_task_id}",
            "account_purpose": "main_diagnostic",
            "overwrite_impact": "overwrites_latest_with_recovery",
            "human_confirmed": True,
            "diagnostic_budget": 1,
            "recovery_budget": 1,
            "recovery_target_rev": 1,
            "gate_snapshot_id": s["main_snap_id"],
        },
    }
    assert c.post(proto_url, headers=h(0), json=save_ok).status_code == 200
    r_perm_ok = c.post(
        proto_url,
        headers=h(0),
        json={
            "action": "permit",
            "protocol_version": "2",
            "task_id": ok_task_id,
            "revision": 1,
            "actor_id": s["runner"],
            "role": "runner",
            "capabilities": ["probe_runner"],
            "account_ref": "acct-main-diag",
            "authorization_ref": f"auth-ok-{ok_task_id}",
            "expires_at": permit_exp,
            "purposes": ["primary"],
            "variants": ["v1"],
            "limits": {"space": 5, "account": 5, "operator": 5, "plan": 2},
        },
    )
    assert r_perm_ok.status_code == 200, r_perm_ok.text
    assert r_perm_ok.json()["gate_decision"] == "ROUTE_MAIN_A"
    assert r_perm_ok.json()["isolate_from_promote_main"] is True

    # Non-maintainer runner can execute request() without Pydantic ValidationError or maintainer-scope crash!
    r_req_ok = c.post(
        proto_url,
        headers=h(1),
        json={
            "action": "request",
            "protocol_version": "2",
            "task_id": ok_task_id,
            "revision": 1,
            "request_id": uuid4().hex,
            "variant": "v1",
            "purpose": "primary",
            "question_ids": ["q4"],
        },
    )
    assert r_req_ok.status_code == 200, r_req_ok.text
    assert r_req_ok.json()["action"] == "RESERVED"

    # --- Web Governance UI endpoints expose probe_isolation + C03 gate_audits ---
    st_res = c.get("/api/v1/probe-governance/status", headers=h(1))
    assert st_res.status_code == 200
    iso_items = st_res.json().get("probe_isolation") or []
    assert any(
        x["op_slug"] == op and x["mode"] == "strict" and x["probe_shell_rev"] == 2
        for x in iso_items
    )
    det_res = c.get("/api/v1/probe-governance/detail", headers=h(0))
    assert det_res.status_code == 200
    assert len(det_res.json().get("gate_audits") or []) >= 1
    assert probe_plans.utcnow() is not None


@pytest.mark.parametrize(
    "fault",
    [
        "broken",
        "wrong_operator",
        "wrong_track",
        "missing_digest",
        "orphan",
        "patch_digest",
        "patch_empty",
        "patch_mismatch",
    ],
)
def test_l5_best_must_be_verifiable_even_with_a_readable_recent_main(
    gate_scenario, fault
):
    from datetime import UTC, datetime
    from uuid import UUID

    from app.platform import judge
    from app.platform.models import ExperimentRun, JudgeSubmission, ProbeEvent

    s = gate_scenario
    space, op = s["space"], s["op"]
    with Session(s["engine"]) as db, db.begin():
        cfg = db.scalar(
            select(OpConfig).where(OpConfig.space_id == space, OpConfig.op_slug == op)
        )
        state = db.scalar(
            select(OpState).where(OpState.space_id == space, OpState.op_slug == op)
        )
        best = db.get(OpSnapshot, state.best_snapshot_id)
        tar = make_tarball_from_files({"op_kernel/recent.cpp": b"void recent() {}\n"})
        path, sha = SnapshotStore().save_snapshot(str(space), op, 4, tarball_bytes=tar)
        recent = OpSnapshot(
            space_id=space,
            op_slug=op,
            rev=4,
            track="main",
            archive_path=path,
            archive_sha256=sha,
        )
        db.add(recent)
        if fault == "broken":
            best.archive_sha256 = "0" * 64
        elif fault == "missing_digest":
            best.archive_sha256 = ""
        elif fault == "orphan" or fault.startswith("patch_"):
            patch = "--- a/op_kernel/main.cpp\n+++ b/op_kernel/main.cpp\n@@ -1 +1 @@\n-// proprietary secret_v4\n+// verified\n"
            name, digest = SnapshotStore().save_snapshot(
                str(space), op, 5, patch_text=patch
            )
            child = OpSnapshot(
                space_id=space,
                op_slug=op,
                rev=5,
                track="main",
                parent_rev=1,
                archive_path=name,
                archive_sha256=digest,
                patch_text=patch,
            )
            db.add(child)
            db.flush()
            valid, error = judge._load_snapshot_source_files(
                db, space, op, child, strict_probe_target=True
            )
            assert not error and valid["op_kernel/main.cpp"].startswith("// verified")
            state.best_snapshot_id = child.id
            if fault == "orphan":
                child.parent_rev = 999
            elif fault == "patch_digest":
                child.archive_sha256 = "0" * 64
            elif fault == "patch_empty":
                child.patch_text = ""
            else:
                child.patch_text = patch.replace("verified", "different")
        elif fault == "wrong_operator":
            best.op_slug = "other-synthetic-op"
        else:
            best.track = "probe_shell"
        run = ExperimentRun(
            space_id=space,
            op_slug=op,
            level="L1",
            base_rev=2,
            snapshot_id=UUID(s["shell_snap_id"]),
            strategy_tag="probe_only:shape_bisect",
            pmu_summary_json={"_probe_only": True},
            decision="queued_probe",
        )
        db.add(run)
        db.flush()
        assert judge._load_snapshot_source_files(db, space, op, recent)[0]
        sub = JudgeSubmission(
            space_id=space,
            op_slug=op,
            run_id=run.id,
            action="probe",
            target_kind="probe",
            snapshot_id=run.snapshot_id,
            queue_status="queued",
        )
        db.add(sub)
        db.flush()
        ok, material = judge._enforce_probe_dispatch_gate(
            db, space, sub, cfg, state, datetime.now(UTC)
        )
        assert not ok and not material
        assert run.decision == sub.queue_status == "canceled"
        assert "best_snapshot_" in sub.error_message
        sub_id = str(sub.id)
    with Session(s["engine"]) as db:
        event = db.scalars(
            select(ProbeEvent).where(
                ProbeEvent.space_id == space,
                ProbeEvent.kind == "gate_decision",
                ProbeEvent.payload["submission_row_id"].as_string() == sub_id,
            )
        ).one()
        assert event.payload["gate_decision"] == "HOLD_UNKNOWN"
        assert event.payload["external_budget"] == 0


def _diagnostic_input(s):
    return dict(
        op_slug=s["op"],
        snapshot_id=s["main_snap_id"],
        problem_type="P4",
        probe_kind="ab_verify",
        overwrite_impact="overwrites_latest_with_recovery",
        human_confirmed=True,
        diagnostic_budget=2,
        recovery_budget=1,
        recovery_target_rev=1,
        authorization_ref="diagnostic-round-trip",
        expires_at=FUTURE,
    )


@pytest.mark.parametrize("mode", ["patch", "override"])
def test_diagnostic_saved_patch_replays_the_audited_artifact(gate_scenario, mode):
    from uuid import UUID

    from app.platform import judge, probe_gate
    from app.platform.models import ExperimentRun, ProbeEvent
    from app.platform.source_materialize import apply_unified_diff_to_files

    s = gate_scenario
    body = _diagnostic_input(s)
    if mode != "override":
        body["diff_patch"] = (
            "--- a/op_kernel/main.cpp\n+++ b/op_kernel/main.cpp\n@@ -1 +1 @@\n"
            "-// proprietary secret_v4\n+// changed by patch\n"
            "--- /dev/null\n+++ b/op_kernel/second.cpp\n@@ -0,0 +1 @@\n+int keep = 2;\n"
        )
    if mode != "patch":
        body["file_overrides"] = {"op_kernel/main.cpp": "void override() {}\n"}
    r = s["client"].post(
        "/api/v1/probe-governance/main-diagnostic/submit", json=body, headers=s["h"]()
    )
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["external_dispatched"] is False
    with Session(s["engine"]) as db:
        run = db.get(ExperimentRun, UUID(doc["run_id"]))
        base, err = judge._load_snapshot_source_files(
            db,
            s["space"],
            s["op"],
            db.get(OpSnapshot, run.snapshot_id),
            strict_probe_target=True,
        )
        assert not err
        files = apply_unified_diff_to_files(base, run.diff_patch)
        if mode != "override":
            assert files["op_kernel/second.cpp"] == "int keep = 2;"
        if mode != "patch":
            assert files["op_kernel/main.cpp"] == "void override() {}\n"
        else:
            assert files["op_kernel/main.cpp"].startswith("// changed by patch")
        audit = db.get(ProbeEvent, UUID(run.pmu_summary_json["_gate_audit_id"]))
        assert (
            probe_gate._manifest_sha256(files)
            == audit.payload["lineage_proof"]["artifact_manifest_sha256"]
            == run.pmu_summary_json["_artifact_manifest_sha256"]
        )


@pytest.mark.parametrize("fault", ["unreadable", "manifest"])
def test_diagnostic_rejects_failed_replay_before_consuming_approval(
    gate_scenario, monkeypatch, fault
):
    from app.platform import judge, probe_gate
    from app.platform.models import ExperimentRun, ProbeEvent

    s = gate_scenario
    body = _diagnostic_input(s)
    body["file_overrides"] = {"op_kernel/main.cpp": "// new\n"}
    original = probe_gate.evaluate_gate

    def change_after_approval(*args, **kwargs):
        gate = original(*args, **kwargs)
        assert gate["gate_decision"] == "ROUTE_MAIN_A"

        def cannot_load(*args, **kw):
            assert kw.get("strict_probe_target") is True
            return {}, "synthetic read error"

        if fault == "unreadable":
            monkeypatch.setattr(judge, "_load_snapshot_source_files", cannot_load)
        else:
            gate["lineage_proof"]["artifact_manifest_sha256"] = "0" * 64
        return gate

    monkeypatch.setattr(probe_gate, "evaluate_gate", change_after_approval)
    r = s["client"].post(
        "/api/v1/probe-governance/main-diagnostic/submit", json=body, headers=s["h"]()
    )
    assert r.status_code == (409 if fault == "unreadable" else 422), r.text
    with Session(s["engine"]) as db:
        assert not db.scalar(
            select(ExperimentRun.id).where(ExperimentRun.space_id == s["space"])
        )
        assert not db.scalar(
            select(ProbeEvent.id).where(
                ProbeEvent.space_id == s["space"],
                ProbeEvent.kind == "main_diag_auth_ref",
            )
        )
        audit = db.scalars(
            select(ProbeEvent).where(
                ProbeEvent.space_id == s["space"], ProbeEvent.kind == "gate_decision"
            )
        ).one()
        assert audit.payload["gate_decision"] == "HOLD_UNKNOWN"
        assert r.json()["code"] in audit.payload["rules_triggered"]


@pytest.mark.parametrize("original", ["// proprietary secret_v4", "wrong context"])
def test_mixed_diagnostic_inputs_are_rejected_before_approval(gate_scenario, original):
    from app.platform.models import ExperimentRun, ProbeEvent

    s = gate_scenario
    body = _diagnostic_input(s)
    body["diff_patch"] = (
        "--- a/op_kernel/main.cpp\n+++ b/op_kernel/main.cpp\n@@ -1 +1 @@\n"
        f"-{original}\n+// candidate\n"
    )
    body["file_overrides"] = {"op_kernel/other.cpp": "void override() {}\n"}
    endpoint = "/api/v1/probe-governance/main-diagnostic/submit"
    response = s["client"].post(endpoint, json=body, headers=s["h"]())
    assert (
        response.status_code == 422
        and response.json()["code"] == "MIXED_DIAGNOSTIC_INPUTS"
    )
    with Session(s["engine"]) as db:
        assert not db.scalar(
            select(ExperimentRun.id).where(ExperimentRun.space_id == s["space"])
        )
        assert not db.scalar(
            select(ProbeEvent.id).where(
                ProbeEvent.space_id == s["space"],
                ProbeEvent.kind == "main_diag_auth_ref",
            )
        )
        audit = db.scalars(
            select(ProbeEvent).where(
                ProbeEvent.space_id == s["space"], ProbeEvent.kind == "gate_decision"
            )
        ).one()
        assert (
            audit.payload["gate_decision"] == "DENY"
            and audit.payload["external_budget"] == 0
        )
        assert original not in json.dumps(audit.payload)
    # Same authorization is still available for the corrected single input.
    del body["diff_patch"]
    retry = s["client"].post(endpoint, json=body, headers=s["h"]())
    assert retry.status_code == 200 and retry.json()["external_dispatched"] is False
