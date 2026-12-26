"""H10. Check actual HTTP bodies, adapter calls, audit output and durable rows."""

import asyncio
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_probe_protocol import env as env

from app.api import platform_routes
from app.errors import ApiError
from app.platform import commander, compute, judge, workflow
from app.platform import material_policy as policy
from app.platform.command_center import council_worker
from app.platform.models import (
    ExperimentRun,
    JudgeSubmission,
    JudgeSubmitter,
    OpSnapshot,
    OpState,
    ProbeAttempt,
)
from app.platform.snapshots import SnapshotStore, make_tarball_from_files
from clients import apex_edge

# Synthetic diff content used to detect accidental disclosure in responses and logs.
PATCH_MARKER = "private-fixture-marker"
PATCH = "--- a/demo.h\n+++ b/demo.h\n@@ -1 +1 @@\n-base\n+" + PATCH_MARKER + "\n"
PUBLIC = "/api/v1/material/public-summary"
FUTURE = "2099-01-01T00:00:00Z"
PAST = "2001-01-01T00:00:00Z"


@pytest.fixture
def scenario(env, tmp_path, monkeypatch):
    c, _, h, engine, space, runner, _ = env
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    storage = SnapshotStore()
    path = Path(os.environ["APEX_MATERIAL_POLICY_FILE"])
    data = json.loads(path.read_text())
    rules = data[str(space)]
    admin = next(k for k in rules["subjects"] if k != runner)
    rules["summary"] = dict(
        approval_id=str(uuid4()), expires_at=FUTURE, public_score=80.3, public_count=5
    )
    rules["subjects"][runner]["role"] = "information"

    def save():
        path.write_text(json.dumps(data))

    save()
    op = "01-concatd"
    snaps = []
    with Session(engine) as db, db.begin():
        workflow.ensure_default_ops(db, space)
        for i in [1, 2]:
            args = (
                dict(tarball_bytes=make_tarball_from_files({"demo.h": b"base\n"}))
                if i == 1
                else dict(patch_text=PATCH)
            )
            name, sha = storage.save_snapshot(str(space), op, i, **args)
            snap = OpSnapshot(
                space_id=space,
                op_slug=op,
                rev=i,
                parent_rev=1 if i == 2 else None,
                archive_path=name,
                archive_sha256=sha,
                patch_text=PATCH if i == 2 else "",
            )
            db.add(snap)
            db.flush()
            snaps.append(snap.id)
        state = db.scalar(
            select(OpState).where(OpState.space_id == space, OpState.op_slug == op)
        )
        state.best_snapshot_id = snaps[0]
        state.base_rev = 1
        state.leader_score = 50
    url = f"/api/v1/snapshots/{snaps[1]}/download"
    return SimpleNamespace(**locals())


def test_information_minimal_http_mcp_and_owner_isolation(scenario, caplog):
    s = scenario
    caplog.set_level(logging.INFO, logger="apex.material")
    assert s.c.get(PUBLIC, headers=s.h(1)).json() == {
        "public_count": 5,
        "public_score": 80.3,
    }
    for method, path in [
        ("GET", s.url),
        ("GET", s.url.replace("/snapshots", "/platform/snapshots")),
        ("GET", f"/api/v1/workflow/ops/{s.op}/snapshots/2/download"),
        ("GET", "/api/v1/compute/runs"),
        ("GET", "/api/v1/events/stream?once=true"),
        ("GET", "/api/v1/command-center/events/stream?once=true"),
        ("POST", "/api/v1/workflow/claim"),
        ("POST", "/api/v1/judge/report-local"),
        ("POST", "/api/v1/command-center/probe-protocol/offers"),
        ("POST", "/api/v1/judge/submitters/register"),
        ("POST", "/api/mcp"),
    ]:
        r = s.c.request(method, path, headers=s.h(1))
        assert r.status_code == 403, (path, r.text)
        assert PATCH_MARKER not in r.text and "archive_path" not in r.text
    assert s.c.get(s.url, headers=s.h(2)).status_code == 404
    assert "READ_ONLY_MATERIAL_SCOPE" in caplog.text
    assert (
        PATCH_MARKER not in caplog.text and s.h(1)["Authorization"] not in caplog.text
    )
    s.rules["summary"]["attachment"] = PATCH_MARKER
    s.save()
    r = s.c.get(PUBLIC, headers=s.h(1))
    assert r.status_code == 403 and PATCH_MARKER not in r.text
    s.path.write_text('{"x":1,"x":2}')
    assert s.c.get(s.url, headers=s.h()).status_code == 403


def test_bound_main_review_revocation_and_parent_digest(scenario, monkeypatch):
    s = scenario
    preview = s.c.get(f"/api/v1/material/snapshots/{s.snaps[1]}/review", headers=s.h())
    assert preview.status_code == 200, preview.text
    material = preview.json()
    assert material["classification"] == "A" and material["dependencies"] == 1
    assert PATCH_MARKER not in preview.text and not material["external_allowed"]
    admin = s.rules["subjects"][s.admin]
    admin["role"] = "main_review"
    s.save()
    assert s.c.get(s.url, headers=s.h()).status_code == 403
    grant = dict(
        approval_id=str(uuid4()),
        expires_at=FUTURE,
        snapshot_id=str(s.snaps[1]),
        material_sha256=material["material_sha256"],
        purpose="main_review",
        channel="internal_snapshot",
        impact="no_overwrite",
        external_budget=0,
    )
    admin["reviews"] = [grant]
    s.save()
    result = s.c.get(s.url, headers=s.h())
    assert (
        result.content == PATCH.encode()
        and "no-store" in result.headers["cache-control"]
    )
    assert (
        s.c.get(f"/api/v1/snapshots/{s.snaps[0]}/download", headers=s.h()).status_code
        == 403
    )
    assert (
        s.c.post(
            "/api/v1/judge/submitters/register",
            headers=s.h(),
            json=dict(kind="main", label="judge"),
        ).status_code
        == 403
    )
    for attr, bad in [
        ("expires_at", PAST),
        ("external_budget", 1),
        ("purpose", "promote_main"),
        ("material_sha256", "0" * 64),
    ]:
        old = grant[attr]
        grant[attr] = bad
        s.save()
        assert s.c.get(s.url, headers=s.h()).status_code == 403
        grant[attr] = old
    s.save()
    read = platform_routes._snapshot_response

    def revoke(snap):
        r = read(snap)
        admin["reviews"] = []
        s.save()
        return r

    with monkeypatch.context() as patch:
        patch.setattr(platform_routes, "_snapshot_response", revoke)
        denied = s.c.get(s.url, headers=s.h())
        assert denied.status_code == 403 and PATCH_MARKER not in denied.text
    admin["reviews"] = [grant]
    s.save()
    with Session(s.engine) as db, db.begin():
        db.get(OpSnapshot, s.snaps[1]).parent_rev = 2
    assert s.c.get(s.url, headers=s.h()).status_code == 403
    assert s.c.get(PUBLIC, headers=s.h(1)).status_code == 200


@pytest.mark.parametrize(
    "action,kind",
    [("probe", "probe"), ("promote_main", "main"), ("rollback_main", "main")],
)
def test_old_queue_and_retry_never_assemble_material(
    scenario, action, kind, monkeypatch
):
    s = scenario

    def unexpected(*a, **kw):
        pytest.fail("assembled before permission")

    monkeypatch.setattr(compute, "resolve_base_tarball_and_patches", unexpected)
    with Session(s.engine) as db, db.begin():
        node = JudgeSubmitter(space_id=s.space, kind=kind, label="old")
        row = JudgeSubmission(
            space_id=s.space,
            op_slug=s.op,
            snapshot_id=s.snaps[1],
            action=action,
            target_kind=kind,
            queue_status="queued",
            attempt_no=2,
            total_attempts=2,
        )
        db.add_all([node, row])
        db.flush()
        sid, rid = node.id, row.id
    for _ in range(2):
        resp = s.c.post(f"/api/v1/judge/submitters/{sid}/poll", headers=s.h())
        assert resp.status_code == 200 and resp.json()["job"] is None
        assert "download" not in resp.text and PATCH_MARKER not in resp.text
    with Session(s.engine) as db:
        assert db.get(JudgeSubmission, rid).queue_status == "queued"
        assert db.get(ProbeAttempt, rid) is None


def test_reanchor_pair_and_rollback_are_held(scenario, caplog):
    from app.platform.models import OpConfig

    s = scenario
    caplog.set_level(logging.INFO, logger="apex.material")
    with Session(s.engine) as db, db.begin():
        # Verify H10 holds reanchor/pair/rollback even when probe_isolation is set to legacy
        cfg = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == s.space, OpConfig.op_slug == s.op
            )
        )
        cfg.bench_profile_json = {
            **(cfg.bench_profile_json or {}),
            "probe_isolation": {"mode": "legacy"},
        }
        db.flush()
        workflow.sync_board_for_space(
            db,
            s.space,
            op_slug=s.op,
            board_data={"boards": [{"slug": s.op, "leader": {"score": 60}}]},
        )
        state = db.scalar(
            select(OpState).where(OpState.space_id == s.space, OpState.op_slug == s.op)
        )
        assert state.dossier_json["score_tracking"]["needs_base_reanchor"]
        with pytest.raises(ApiError, match="外发"):
            judge.trigger_manual_rollback(
                db, s.space, op_slug=s.op, actor_name="review"
            )
        for materials in (
            dict(diff_patch=PATCH),
            dict(file_overrides={"demo.h": PATCH_MARKER}),
        ):
            with pytest.raises(ApiError, match="外发"):
                workflow.submit_probe_only(
                    db,
                    s.space,
                    op_slug=s.op,
                    agent_id=s.runner,
                    actor_name="agent",
                    user_id=None,
                    base_rev=1,
                    paired_with_baseline=True,
                    force=True,
                    **materials,
                )
        assert not db.scalar(
            select(JudgeSubmission.id).where(JudgeSubmission.space_id == s.space)
        )
        assert not db.scalar(
            select(ExperimentRun.id).where(ExperimentRun.space_id == s.space)
        )
    assert all(
        k in caplog.text for k in ("base_reanchor", "probe_pair", "manual_rollback")
    )
    assert PATCH_MARKER not in caplog.text
    assert (
        policy.classify(protected=["parent"], unresolved=["log"], approved_summary=True)
        == "A"
    )
    assert policy.classify(unresolved=["url"], approved_summary=True) == "UNKNOWN"
    assert policy.classify(independent_source=True) == "B"
    assert not policy.external(s.space, "pair", "probe", independent_source=True)


def test_report_local_cannot_change_purpose(scenario):
    s = scenario
    with Session(s.engine) as db, db.begin():
        row = ExperimentRun(
            space_id=s.space,
            op_slug=s.op,
            level="L1",
            base_rev=1,
            snapshot_id=s.snaps[1],
            pmu_summary_json={"_probe_only": True},
            strategy_tag="not_a_trusted_label",
        )
        db.add(row)
        db.flush()
        rid = row.id
    resp = s.c.post(
        "/api/v1/judge/report-local",
        headers=s.h(),
        json=dict(
            run_id=str(rid),
            kind="main",
            submission_id="receipt",
            score=99,
            status="Pass",
        ),
    )
    assert resp.status_code == 403 and resp.json()["code"] == "LOCAL_PURPOSE_MISMATCH"
    with Session(s.engine) as db:
        assert not db.scalar(
            select(JudgeSubmission.id).where(JudgeSubmission.space_id == s.space)
        )


def test_clients_and_model_stop_before_io(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="apex.material")
    for role in ["both", "submitter"]:
        with pytest.raises(apex_edge.EdgeError, match="EXTERNAL_GATE_DISABLED"):
            apex_edge.run_edge_loop(SimpleNamespace(role=role, daemon=True))
    for kind in ("main", "probe"):
        with pytest.raises(apex_edge.EdgeError, match="EXTERNAL_GATE_DISABLED"):
            apex_edge._execute_judge_job(
                None,
                dict(download_path=PATCH_MARKER, id="fake"),
                kind=kind,
                session_path=tmp_path,
                submit_cmd=PATCH_MARKER,
            )
    with pytest.raises(apex_edge.EdgeError, match="EXTERNAL_GATE_DISABLED"):
        apex_edge._builtin_cannjudge_submit(
            code_dir=tmp_path, session_path=tmp_path, problem_id="demo"
        )
    args = dict(endpoints=[], headers={}, timeout_s=1)
    body = {"messages": [dict(role="user", content=PATCH_MARKER)]}
    assert (
        commander._call_chat_completions(**args, req_body=body)[-1]
        == "EXTERNAL_GATE_DISABLED"
    )
    assert (
        commander._run_brain_tool_loop(
            **args, base_req_body=body, tool_executor=pytest.fail
        )[-1]
        == "EXTERNAL_GATE_DISABLED"
    )
    assert (
        asyncio.run(council_worker._request(**args, req_body=body))[-1]
        == "EXTERNAL_GATE_DISABLED"
    )
    assert PATCH_MARKER not in caplog.text


def test_revoked_token_before_response_sends_no_snapshot(scenario, monkeypatch):
    from datetime import UTC, datetime
    from uuid import UUID

    from app.models import AgentCredential

    s = scenario
    read = platform_routes._snapshot_response

    def revoke(snap):
        result = read(snap)
        with Session(s.engine) as db, db.begin():
            db.get(AgentCredential, UUID(s.admin)).revoked_at = datetime.now(UTC)
        return result

    monkeypatch.setattr(platform_routes, "_snapshot_response", revoke)
    denied = s.c.get(s.url, headers=s.h())
    assert denied.status_code == 403 and PATCH_MARKER not in denied.text
    assert s.c.get(PUBLIC, headers=s.h(1)).status_code == 200


def test_no_policy_no_material_or_mcp(scenario, monkeypatch):
    s = scenario
    monkeypatch.delenv("APEX_MATERIAL_POLICY_FILE")
    for method, path in [
        ("GET", s.url),
        ("GET", "/api/v1/compute/runs"),
        ("POST", "/api/mcp"),
        ("POST", "/api/v1/workflow/claim"),
        ("GET", "/api/v1/command-center/events/stream?once=true"),
    ]:
        assert s.c.request(method, path, headers=s.h()).status_code == 403


def test_council_no_charge_or_context_and_main_without_dispatch(scenario):
    s = scenario
    assert (
        council_worker.consult(None, None, "commander", [], [])["error"]
        == "EXTERNAL_GATE_DISABLED"
    )
    with Session(s.engine) as db, db.begin():
        run = ExperimentRun(
            space_id=s.space,
            op_slug=s.op,
            level="L1",
            base_rev=1,
            snapshot_id=s.snaps[1],
        )
        db.add(run)
        db.flush()
        rid = str(run.id)
    endpoint = "/api/v1/judge/report-local"
    data = dict(run_id=rid, submission_id="offline", status="Pass", score=97)
    assert s.c.post(endpoint, headers=s.h(), json=data).status_code == 422
    assert (
        s.c.post(endpoint, headers=s.h(), json=dict(data, kind="main")).status_code
        == 403
    )
    report = s.c.post(endpoint, headers=s.h(), json=dict(data, kind="probe")).json()
    assert report["acceptance"] == "pending" and report["source"] == "unverified_local"
    with Session(s.engine) as db:
        st = db.scalar(
            select(OpState).where(OpState.space_id == s.space, OpState.op_slug == s.op)
        )
        assert st.best_snapshot_id == s.snaps[0] and st.base_rev == 1


@pytest.mark.parametrize(
    "kind,action,status", [("main", "promote_main", "Fail"), ("probe", "probe", "Pass")]
)
def test_prior_dispatch_preserved_without_automatic_follow_up(
    scenario, kind, action, status, caplog
):
    from datetime import UTC, datetime

    from app.platform.models import OpConfig
    from app.platform.probe_budget import reserve_dispatch

    s = scenario
    caplog.set_level(logging.INFO, logger="apex.material")
    with Session(s.engine) as db, db.begin():
        sender = JudgeSubmitter(space_id=s.space, kind=kind, label="preexisting")
        run = ExperimentRun(
            space_id=s.space,
            op_slug=s.op,
            level="L1",
            base_rev=1,
            snapshot_id=s.snaps[1],
        )
        db.add_all([sender, run])
        db.flush()
        now = datetime.now(UTC)
        row = JudgeSubmission(
            space_id=s.space,
            op_slug=s.op,
            action=action,
            target_kind=kind,
            run_id=run.id,
            submitter_id=sender.id,
            snapshot_id=run.snapshot_id,
            queue_status="dispatched",
            dispatched_at=now,
        )
        db.add(row)
        db.flush()
        assert reserve_dispatch(db, row, sender, now) == "reserved"
        cfg = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == s.space, OpConfig.op_slug == s.op
            )
        )
        cfg.bench_profile_json = {
            **(cfg.bench_profile_json or {}),
            "probe_isolation": {"mode": "legacy"},
        }
        threshold = cfg.min_gain
        state = db.scalar(
            select(OpState).where(OpState.space_id == s.space, OpState.op_slug == s.op)
        )
        score = judge.get_effective_main_anchor(state)[0] + threshold
        sid = row.id
    r = s.c.post(
        f"/api/v1/judge/submissions/{sid}/report",
        headers=s.h(),
        json=dict(status=status, submission_id="prior", score=score),
    )
    assert r.status_code == 200, r.text
    assert r.json()["run_decision"] == "material_review"
    if kind == "main":
        assert r.json()["rollback_locked"]
    else:
        assert not r.json()["grey_zone_retest_queued"]
    with Session(s.engine) as db:
        assert list(
            db.scalars(
                select(JudgeSubmission.id).where(JudgeSubmission.space_id == s.space)
            )
        ) == [sid]
        assert db.get(ProbeAttempt, sid).state == "consumed"


def test_policy_rechecked_after_identity_query(scenario):
    from uuid import UUID

    from app.auth import Principal, credential_guard
    from app.models import AgentCredential

    s = scenario
    with Session(s.engine) as db:
        cred = db.get(AgentCredential, UUID(s.admin))
        principal = Principal(
            cred.id, s.space, cred.team_id, frozenset(cred.scopes), cred.owner_user_id
        )
        digest = cred.token_hash
    assert credential_guard(s.engine, principal, digest, lambda: True)()
    checks = iter([True, False])
    assert not credential_guard(s.engine, principal, digest, lambda: next(checks))()


def test_tokens_cannot_inherit_owner_material_policy(scenario):
    s = scenario
    rules = policy.policy(s.space)
    admin_id = next(k for k, v in rules.subjects.items() if v.role == "internal")
    info_id = next(k for k, v in rules.subjects.items() if v.role == "information")
    actor = SimpleNamespace(space_id=s.space, agent_id=uuid4(), user_id=admin_id)
    with pytest.raises(ApiError, match="材料") as denied:
        policy.binding(actor, rules)
    assert denied.value.code == "UNBOUND_OR_EXPIRED"
    actor.agent_id = info_id
    assert policy.binding(actor, rules).role == "information"
    actor.agent_id = admin_id
    assert policy.binding(actor, rules).role == "internal"


@pytest.mark.parametrize(
    "unsafe", ["symlink", "group", "world", "directory", "oversize", "fifo"]
)
def test_policy_rejects_insecure_files(scenario, monkeypatch, unsafe):
    s = scenario
    path = s.path
    assert policy.policy(s.space)
    if unsafe == "symlink":
        link = path.with_suffix(".link")
        link.symlink_to(path)
        path = link
    elif unsafe == "directory":
        path = path.parent
    elif unsafe == "fifo":
        path = path.with_suffix(".fifo")
        os.mkfifo(path)
    elif unsafe == "oversize":
        path.write_text(path.read_text() + " " * (1 << 20))
    else:
        path.chmod(0o620 if unsafe == "group" else 0o602)
    monkeypatch.setenv("APEX_MATERIAL_POLICY_FILE", str(path))
    with pytest.raises(ApiError) as denied:
        policy.policy(s.space)
    assert denied.value.code == "POLICY_UNAVAILABLE"


def test_normalized_local_receipt_never_counts_as_a_probe_attempt(scenario):
    s = scenario
    with Session(s.engine) as db, db.begin():
        run = ExperimentRun(
            space_id=s.space,
            op_slug=s.op,
            level="L1",
            base_rev=1,
            snapshot_id=s.snaps[1],
            decision="queued_probe",
        )
        db.add(run)
        db.flush()

        def local(receipt):
            return judge.report_local_submission(
                db,
                s.space,
                op_slug=s.op,
                actor_name="fixture",
                target_kind="probe",
                status="Pass",
                submission_id=receipt,
                run_id=run.id,
            )

        for receipt in ("    ", "x" * 81):
            with pytest.raises(ApiError) as invalid:
                local(receipt)
            assert invalid.value.status_code == 422
        local("  case-1\t")
        old = db.scalars(
            select(JudgeSubmission).where(JudgeSubmission.run_id == run.id)
        ).one()
        assert old.submission_id == "case-1"
        with pytest.raises(ApiError) as duplicate:
            local("case-1 ")
        assert duplicate.value.code == "RECEIPT_ALREADY_BOUND"
        first = JudgeSubmission(
            space_id=s.space,
            op_slug=s.op,
            action="probe",
            target_kind="probe",
            run_id=run.id,
            queue_status="dispatched",
            attempt_no=1,
            total_attempts=2,
        )
        db.add(first)
        db.flush()
        old.submission_id = " case-1 "
        db.flush()
        with pytest.raises(ApiError) as previous:
            judge.report_judge_submission(
                db, s.space, first.id, status="SUBMIT_ERROR", submission_id="case-1"
            )
        assert previous.value.code == "RECEIPT_ALREADY_BOUND"
        result = judge.report_judge_submission(
            db, s.space, first.id, status="SUBMIT_ERROR", submission_id="  case-2  "
        )
        assert result["queue_status"] == "failed" and first.submission_id == "case-2"
        assert run.decision == "queued_probe"
