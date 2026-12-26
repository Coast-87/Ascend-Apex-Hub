"""Synthetic V2 protocol, ACL, idempotency and concurrent accounting checks."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import cache
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from material_fixtures import enroll, simulated_judge
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.admin import create_private_space, issue_token
from app.auth import SCOPES
from app.main import app
from app.platform import probe_plans
from app.platform.command_center.dispatcher import dispatch_one_command_center_task
from app.platform.models import OpConfig, OpSnapshot, OpState, ProbeAttempt, ProbeEvent
from app.platform.probe_protocol import ROLES, legacy_mode
from app.platform.snapshots import SnapshotStore, make_tarball_from_files
from clients.apex_coder_worker import select_next_work_item

URL = "/api/v1/command-center/probe-protocol"


@pytest.fixture
def env(monkeypatch, tmp_path):
    root = os.getenv("APEX_TEST_DB_URL")
    api = os.getenv("APEX_TEST_API_DB_URL")
    if not root or not api:
        pytest.skip("Requires an isolated PostgreSQL instance")
    engine = create_engine(root)
    monkeypatch.setenv("APEX_DATABASE_URL", api)
    with Session(engine) as db, db.begin():
        key = uuid4().hex
        space, team = create_private_space(db, "test-" + key, "team-" + key)
        other, ot = create_private_space(db, "other-" + key, "ot-" + key)
        users = [
            issue_token(db, space, team, list(SCOPES)),
            issue_token(db, space, team, ["knowledge:read", "proposals:write"]),
            issue_token(db, other, ot, list(SCOPES)),
        ]
    monkeypatch.setenv("APEX_MATERIAL_POLICY_FILE", str(tmp_path / "policy.json"))
    enroll(space, users[0][0], users[1][0])
    enroll(other, users[2][0])
    now = datetime(2030, 2, 1, 8, tzinfo=UTC)
    clock = [now]
    monkeypatch.setattr(probe_plans, "utcnow", lambda: clock[0])
    with TestClient(app) as client:

        def post(doc, actor=0, code=200):
            response = client.post(URL, headers=headers(actor), json=doc)
            assert response.status_code == code, response.text
            return response.json()

        def headers(i=0):
            return {"Authorization": "Bearer " + users[i][1]}

        yield client, post, headers, engine, space, str(users[1][0]), clock
    engine.dispose()


def plan(mode="device_measurement", task_limit=3):
    ref = uuid4().hex
    questions = [
        dict(
            question_id=k,
            problem_type="P1",
            subject="panel",
            attribute=k,
            condition="small",
            decision="measure",
        )
        for k in ("rank", "dtype")
    ]
    return dict(
        action="save",
        task_id=ref,
        protocol_version="2",
        revision=1,
        brief=dict(
            scope=dict(
                platform="sample",
                competition_id="demo",
                problem_id="p1",
                op_slug="demo",
            ),
            task_kind="REQUEST_PROBE",
            probe_kind="custom",
            target_signature="panel",
            goal="review",
            baseline="A",
            abort_rule="stop",
            acceptance_rule="trace",
            deadline="2030-02-05T00:00:00Z",
            questions=questions,
            task_limit=task_limit,
        ),
        plan=dict(
            plan_id="p" + ref,
            revision=1,
            skill_version="1.0.0",
            execution_mode=mode,
            hypothesis="rank",
            observable="trace",
            control="same",
            error_requirement="exact",
            expected_cost=int(mode in {"device_measurement", "external_measurement"}),
            required_capabilities=["trace"],
            environment="sim",
            window="warm",
            material_ref="fixture",
            route_ref="offline",
            authorization_ref="grant" + ref,
        ),
    )


@pytest.fixture
def measured_plan(env, monkeypatch, tmp_path):
    """Exercise the real gate using a per-space synthetic probe shell."""
    _, _, _, engine, space, _, _ = env
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path / "snapshots"))

    @cache
    def seed_shell():
        tar = make_tarball_from_files(
            {".probe-shell-only": b"fixture", "op_kernel/demo.cpp": b"void probe() {}"}
        )
        path, sha = SnapshotStore().save_snapshot(
            str(space), "demo", 2, tarball_bytes=tar
        )
        shell_id = uuid4()
        with Session(engine) as db, db.begin():
            db.add(
                OpSnapshot(
                    id=shell_id,
                    space_id=space,
                    op_slug="demo",
                    rev=2,
                    track="probe_shell",
                    archive_path=path,
                    archive_sha256=sha,
                )
            )
            db.flush()
            db.add(
                OpConfig(
                    space_id=space,
                    op_slug="demo",
                    display_name="Demo",
                    probe_shell_snapshot_id=shell_id,
                )
            )
            db.add(OpState(space_id=space, op_slug="demo"))
        return shell_id

    def build(mode="device_measurement", task_limit=3):
        doc = plan(mode, task_limit)
        doc["brief"]["probe_kind"] = "shape_bisect"
        doc["plan"].update(
            account_purpose="probe_b_candidate", gate_snapshot_id=str(seed_shell())
        )
        return doc

    return build


def cmd(d, action, **kwargs):
    return dict(
        task_id=d["task_id"],
        protocol_version="2",
        revision=d["revision"],
        action=action,
        **kwargs,
    )


def permit(d, actor, n=3):
    return cmd(
        d,
        "permit",
        actor_id=actor,
        role=ROLES[d["plan"]["execution_mode"]],
        authorization_ref=d["plan"]["authorization_ref"],
        capabilities=["trace"],
        account_ref="runner",
        expires_at="2030-02-04T00:00:00Z",
        limits=dict(space=n, operator=n, account=n, plan=n),
        variants=["A", "B", "C"],
        purposes=["primary", "baseline", "grey", "retry", "restore"],
    )


def request(d, variant="A", **changes):
    return {
        **cmd(
            d,
            "request",
            request_id=uuid4().hex,
            variant=variant,
            question_ids=["rank", "dtype"],
        ),
        **changes,
    }


def test_preview_and_legacy_guards(env):
    client, post, h, engine, space, runner, clock = env
    d = plan("review_only")
    preview = post(dict(d, action="preview"))
    assert not preview["executable"] and preview["role"] == "analyst"
    path = URL + "/" + d["task_id"]
    assert client.get(path, headers=h()).status_code == 404
    post(dict(d, unexpected=True), code=422)
    r = post(d)
    assert client.get(path, headers=h(2)).status_code == 404
    assert client.get(path, headers=h(1)).status_code == 404
    work = r["command_task_id"]
    assert not dispatch_one_command_center_task(engine, task_id=UUID(work))
    assert (
        client.post(
            f"/api/v1/command-center/tasks/{work}/ack", headers=h(), json={}
        ).status_code
        == 409
    )
    assert post(request(d))["research"]["resolution"] == "review_only"
    with Session(engine) as db:
        assert (
            db.scalar(select(ProbeAttempt).where(ProbeAttempt.space_id == space))
            is None
        )
    post(cmd(d, "stop", reason="achieved"))
    post(request(d), code=409)


@pytest.mark.parametrize("kind", ["shape_bisect", "custom"])
@pytest.mark.parametrize("mode", ["device_measurement", "external_measurement"])
@pytest.mark.parametrize(
    "missing",
    [
        {"gate_snapshot_id"},
        {"account_purpose"},
        {"gate_snapshot_id", "account_purpose"},
    ],
)
def test_p1_missing_gate_binding_cannot_authorize_or_reserve(
    env, measured_plan, kind, mode, missing
):
    _, post, _, engine, space, runner, _ = env
    doc = measured_plan(mode)
    doc["brief"]["probe_kind"] = kind
    for name in missing:
        del doc["plan"][name]
    assert doc["plan"]["material_ref"]  # An adapter label is not material evidence.
    assert set(post(dict(doc, action="preview"))["missing"]) == missing
    assert set(post(doc)["missing"]) == missing
    assert post(permit(doc, runner), code=409)["code"] == "MISSING_EXECUTION_CONDITIONS"
    post(request(doc, force=True), actor=1, code=403)
    with Session(engine) as db:
        assert not db.scalar(
            select(ProbeEvent.id).where(
                ProbeEvent.space_id == space,
                ProbeEvent.kind.in_(("permit", "permit_ref", "permit_gate", "request")),
            )
        )
        assert not db.scalar(
            select(ProbeAttempt.id).where(ProbeAttempt.space_id == space)
        )


def test_p1_old_permit_without_gate_proof_cannot_reserve(env, measured_plan):
    _, post, _, engine, space, runner, _ = env
    doc = measured_plan()
    doc["plan"].pop("gate_snapshot_id")
    doc["plan"].pop("account_purpose")
    post(doc)
    task = UUID(doc["task_id"])
    # Simulate a permit persisted by the previous server, before the fix.
    with Session(engine) as db, db.begin():
        saved = db.scalar(
            select(ProbeEvent).where(
                ProbeEvent.space_id == space,
                ProbeEvent.task_id == task,
                ProbeEvent.kind == "save",
            )
        )
        db.add(
            ProbeEvent(
                space_id=space,
                actor_id=saved.actor_id,
                task_id=task,
                revision=1,
                kind="permit",
                event_key=probe_plans.digest(task, 1),
                payload=permit(doc, runner),
            )
        )
    assert post(request(doc), 1, 403)["code"] == "PERMIT_GATE_REQUIRED"
    with Session(engine) as db:
        assert not db.scalar(
            select(ProbeAttempt.id).where(ProbeAttempt.space_id == space)
        )


@pytest.mark.parametrize("action", ["claim", "renew"])
def test_p1_rechecks_approved_snapshot_before_booking_and_lease(
    env, measured_plan, action
):
    _, post, _, engine, space, runner, clock = env
    invalid = measured_plan()
    invalid["plan"]["gate_snapshot_id"] = str(uuid4())
    post(invalid)
    assert post(permit(invalid, runner), code=409)["code"] == "PROBE_GATE_HOLD_UNKNOWN"

    doc = measured_plan()
    post(doc)
    assert post(permit(doc, runner))["gate_decision"] == "ALLOW_PROBE_B"
    reserved = post(request(doc), 1)
    assert reserved["action"] == "RESERVED"
    if action == "renew":
        post(cmd(doc, "claim", attempt_id=reserved["attempt_id"]), 1)
    with Session(engine) as db:
        original_lease = db.get(ProbeAttempt, UUID(reserved["attempt_id"])).lease_until
    clock[0] += timedelta(minutes=1)
    # Same snapshot id, valid new archive, but different from the approved manifest.
    changed = make_tarball_from_files(
        {".probe-shell-only": b"fixture", "op_kernel/demo.cpp": b"void changed() {}"}
    )
    path, sha = SnapshotStore().save_snapshot(
        str(space), "demo", 3, tarball_bytes=changed
    )
    with Session(engine) as db, db.begin():
        snap = db.get(OpSnapshot, UUID(doc["plan"]["gate_snapshot_id"]))
        snap.archive_path, snap.archive_sha256 = path, sha
    assert post(request(doc, "B"), 1, 409)["code"] == "GATE_MATERIAL_CHANGED"
    assert (
        post(cmd(doc, action, attempt_id=reserved["attempt_id"]), 1, 409)["code"]
        == "GATE_MATERIAL_CHANGED"
    )
    with Session(engine) as db:
        attempt = db.scalars(
            select(ProbeAttempt).where(ProbeAttempt.space_id == space)
        ).one()
        assert attempt.state == ("reserved" if action == "claim" else "claimed")
        assert attempt.lease_until == original_lease


def test_roles_expiry_and_revisions(env, measured_plan):
    c, post, h, engine, space, runner, clock = env
    d = measured_plan()
    post(d)
    g = permit(d, runner)
    post(g, 1, 403)
    post(dict(g, role="coder"), code=403)
    post(dict(g, capabilities=[]), code=403)
    post(g)
    post(request(d), code=403)
    post(request(d, variant="unapproved"), 1, 403)
    a = post(request(d), 1)["attempt_id"]
    post(cmd(d, "claim", attempt_id=a), 0, 403)
    post(cmd(d, "claim", attempt_id=a), 1)
    post(cmd(d, "renew", attempt_id=a), 1)
    nxt = dict(d, revision=2, plan=dict(d["plan"], revision=2, parent_revision=1))
    post(nxt)
    post(dict(g, revision=2), code=409)
    post(request(nxt, "B"), 1, 403)
    post(cmd(d, "renew", attempt_id=a), 1, 409)
    post(cmd(d, "consumed", attempt_id=a, receipt="late"), 1)
    assert post(cmd(d, "consumed", attempt_id=a, receipt="late"), 1)["replayed"]
    post(cmd(d, "consumed", attempt_id=a, receipt="different"), 1, 409)
    assert c.get(URL + "/" + d["task_id"], headers=h()).json()["revision"] == 2
    bad = measured_plan()
    bad["plan"]["material_ref"] = None
    assert "material_ref" in post(bad)["missing"]
    post(permit(bad, runner), code=409)
    ext = measured_plan("external_measurement")
    post(ext)
    post(permit(ext, runner), code=403)
    post(request(ext), 1, 403)


def test_concurrent_last_slot_and_unknown(env, measured_plan):
    c, post, h, engine, space, runner, clock = env
    d = measured_plan()
    post(d)
    post(permit(d, runner, 1))

    def send(variant):
        return c.post(URL, headers=h(1), json=request(d, variant))

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(send, ["A", "B"]))
    assert sorted(r.status_code for r in responses) == [200, 409]
    a = next(r.json()["attempt_id"] for r in responses if r.status_code == 200)
    post(cmd(d, "claim", attempt_id=a), 1)
    clock[0] += timedelta(days=1)
    post(request(d, "C", force=True), 1, 409)
    post(cmd(d, "uncertain", attempt_id=a, reason="timeout"), 1)
    post(cmd(d, "released", attempt_id=a, reason="unknown"), 1, 409)
    post(cmd(d, "released", attempt_id=a, reason="verified no send"))
    b = post(request(d, "C", purpose="restore"), 1)
    assert b["remaining"]["space"] == 0
    clock[0] += timedelta(minutes=16)
    assert post(request(d, "C", purpose="retry"), 1)["action"] == "RESERVED"
    post(cmd(d, "claim", attempt_id=b["attempt_id"]), 1, 409)


def test_concurrent_same_work_and_replay(env, measured_plan):
    _, post, _, engine, space, runner, clock = env
    d = measured_plan()
    post(d)
    post(permit(d, runner))
    one = request(d)
    two = request(d, purpose="retry", force=True, question_ids=["rank"])
    with ThreadPoolExecutor(2) as pool:
        out = list(pool.map(lambda q: post(q, 1), [one, two]))
    assert {v["action"] for v in out} == {"RESERVED", "IN_FLIGHT_WAIT"}
    assert post(one, 1) == out[0]
    post(dict(one, variant="B"), 1, 409)
    with Session(engine) as db:
        assert (
            len(
                db.scalars(
                    select(ProbeAttempt).where(ProbeAttempt.space_id == space)
                ).all()
            )
            == 1
        )
    a = next(v["attempt_id"] for v in out if "attempt_id" in v)
    post(cmd(d, "claim", attempt_id=a), 1)
    post(cmd(d, "consumed", attempt_id=a, receipt="one"), 1)
    b = post(request(d, "B", purpose="baseline"), 1)["attempt_id"]
    post(cmd(d, "claim", attempt_id=b), 1)
    post(cmd(d, "consumed", attempt_id=b, receipt="one"), 1, 409)
    post(cmd(d, "consumed", attempt_id=b, receipt="two"), 1)
    assert post(request(d, "C", purpose="grey"), 1)["remaining"]["task"] == 0
    post(request(d, "B", force=True), 1, 409)


def test_partial_history_and_withdrawal(env):
    c, post, h, engine, space, runner, clock = env
    d = plan("historical_import")
    post(d)
    obs = cmd(
        d,
        "observation",
        observation_id="o1",
        question_ids=["rank", "dtype"],
        source="receipt1",
        measured_at="2023-12-20T12:00:00Z",
        value=3,
        unit="axes",
        version="A",
        window="warm",
        hit="yes",
    )
    post(obs, 1, 403)
    post(dict(obs, value=True), code=422)
    post(obs)
    post(dict(obs, source="receipt2", observation_id="o2"))
    claim = cmd(
        d,
        "claim_record",
        claim_id="known",
        claim_revision=1,
        question_id="rank",
        observation_ids=["o1", "o2"],
        conditions="small",
        value="3",
    )
    post(claim)
    post(dict(claim, value="4"), code=409)
    post(
        dict(
            claim,
            claim_id="unknown",
            question_id="dtype",
            value=None,
            unknown="unmeasured",
            observation_ids=[],
        )
    )
    allow = cmd(
        d,
        "allow_reuse",
        claim_id="known",
        claim_revision=1,
        reason="same panel",
        valid_until="2030-02-03T00:00:00Z",
    )
    post(allow, code=409)
    post(
        cmd(
            d,
            "review_claim",
            claim_id="known",
            claim_revision=1,
            question_id="rank",
            acceptance="accepted",
            verdict="confirmed",
            grade="B",
            value_state="VALUE",
            details={"attribute": "rank"},
            reason="matching",
        )
    )
    post(allow)
    other = plan("review_only")
    post(other)
    post(dict(claim, task_id=other["task_id"]), code=409)
    r = post(request(other))
    assert r["research"]["resolution"] == "partial" and r["research"]["remaining"] == [
        "dtype"
    ]
    assert (
        post(request(other, question_ids=["rank"]))["research"]["resolution"]
        == "covered"
    )
    post(request(other), 2, 404)
    cross = plan("review_only")
    cross["brief"]["scope"]["problem_id"] = "different"
    post(cross)
    assert not post(request(cross))["research"]["known"]
    changed = plan("review_only")
    changed["brief"]["target_signature"] = "other"
    post(changed)
    assert not post(request(changed))["research"]["known"]
    post(dict(allow, action="withdraw_reuse"))
    assert not post(request(other))["research"]["known"]


@pytest.mark.parametrize(
    "kind",
    [
        "REQUEST_PROBE",
        "shape_bisect",
        "custom",
        "COLLECT_EVIDENCE",
        "PROBE_V2",
        "unknown",
    ],
)
def test_coder_excludes_information_work(kind):
    assert legacy_mode(kind) != "implementation"
    orders = [
        dict(order_id="a", task_kind=kind, status="queued"),
        dict(order_id="b", task_kind="RUN_EXPERIMENT", status="queued"),
    ]
    assert (
        select_next_work_item({"commander_block": {"active_orders": orders}})[
            "order_id"
        ]
        == "b"
    )


def test_judge_timeout_holds_quota_until_evidence(env, monkeypatch):
    simulated_judge(monkeypatch)
    from app.platform import compute, judge
    from app.platform.models import JudgeSubmission, JudgeSubmitter, OpConfig

    c, post, h, engine, space, runner, clock = env
    monkeypatch.setattr(judge, "_utcnow", lambda: clock[0])
    monkeypatch.setattr(
        compute, "resolve_base_tarball_and_patches", lambda *a, **kw: {}
    )
    with Session(engine) as db, db.begin():
        db.add(
            OpConfig(
                space_id=space,
                op_slug="demo",
                display_name="Demo",
                bench_profile_json={"probe_isolation": {"mode": "legacy"}},
            )
        )
        sub = JudgeSubmitter(
            space_id=space, label="synthetic", kind="probe", daily_limit=1
        )
        db.add(sub)
        db.flush()
        actor = sub.id
        for attempt in (1, 2):
            db.add(
                JudgeSubmission(
                    space_id=space,
                    op_slug="demo",
                    action="probe",
                    target_kind="probe",
                    attempt_no=attempt,
                    total_attempts=2,
                )
            )
        db.flush()
        job = judge.poll_judge_submission(db, space, actor)
        assert job and job["attempt_no"] == 1
    clock[0] += timedelta(hours=2)
    with Session(engine) as db, db.begin():
        stats = judge.reap_stale_judge_submissions(db, space)
        assert (
            stats["requeued_submissions"] == 0 and stats["uncertain_submissions"] == 1
        )
        assert not judge.poll_judge_submission(db, space, actor)
    url = URL + "/reconcile/" + job["submission_row_id"] + "/unsent"
    assert (
        c.post(url, headers=h(1), json={"evidence_ref": "check-1"}).status_code == 403
    )
    assert c.post(url, headers=h(), json={"evidence_ref": "check-1"}).status_code == 200
    with Session(engine) as db, db.begin():
        job2 = judge.poll_judge_submission(db, space, actor)
        assert job2 and job2["attempt_no"] == 2
        sid = UUID(job2["submission_row_id"])
        assert (
            judge.report_judge_submission(
                db, space, sid, status="SUBMIT_ERROR", submission_id=" \t "
            )["queue_status"]
            == "dispatched"
        )
        assert db.get(ProbeAttempt, sid).state == "uncertain"
        assert db.get(JudgeSubmission, sid).status == "PENDING_RECONCILIATION"
        assert not db.get(JudgeSubmission, sid).submission_id
        assert not judge.poll_judge_submission(db, space, actor)


def test_legacy_force_preserves_an_uncertain_attempt(env):
    from app.platform import probes
    from app.platform.models import ProbeRecord

    _, _, _, engine, space, _, _ = env
    with Session(engine) as db, db.begin():
        old = datetime.now(UTC) - timedelta(days=2)
        held = ProbeRecord(
            space_id=space,
            op_slug="demo",
            probe_kind="custom",
            target_signature="same",
            created_at=old,
            status="running",
        )
        unused = ProbeRecord(
            space_id=space,
            op_slug="demo",
            probe_kind="custom",
            target_signature="unused",
            created_at=old,
            status="reserved",
        )
        db.add_all([held, unused])
        db.flush()
        assert probes.reap_expired_probes(db, space) == 1
        assert unused.status == "cancelled" and held.status == "running"
        assert (
            probes.reserve_probe(
                db,
                space,
                op_slug="demo",
                probe_kind="custom",
                target_signature="same",
                force=True,
            )["action"]
            == "IN_FLIGHT_WAIT"
        )


def test_revoked_and_expired_lease(env, measured_plan):
    client, post, headers, _, _, runner, clock = env
    d = measured_plan()
    post(d)
    post(permit(d, runner))
    a = post(request(d), 1)["attempt_id"]
    post(cmd(d, "claim", attempt_id=a), 1)
    path = URL + "/" + d["task_id"]
    assert client.get(path, headers=headers(1)).status_code == 200
    post(cmd(d, "stop", reason="revoked"))
    assert client.get(path, headers=headers(1)).status_code == 404
    post(cmd(d, "renew", attempt_id=a), 1, 409)
    post(cmd(d, "consumed", attempt_id=a, receipt="late1"), 1)
    d = measured_plan()
    post(d)
    post(permit(d, runner))
    clock[0] += timedelta(days=3)
    post(request(d), 1, 403)


def test_attempt_observation_is_bound_to_the_actual_request(env, measured_plan):
    _, post, _, _, _, runner, _ = env
    d = measured_plan()
    post(d)
    post(permit(d, runner))
    req = request(d)
    a = post(req, 1)["attempt_id"]
    post(cmd(d, "claim", attempt_id=a), 1)
    post(cmd(d, "consumed", attempt_id=a, receipt="receipt-a"), 1)
    obs = cmd(
        d,
        "observation",
        observation_id="a",
        question_ids=["rank", "dtype"],
        request_id=req["request_id"],
        attempt_id=a,
        source="receipt-a",
        measured_at="2030-02-01T08:00:00Z",
        value=3,
        unit="axes",
        version="A",
        window="warm",
        hit="yes",
    )
    post(dict(obs, source="different"), 1, 409)
    post(dict(obs, request_id="wrong"), 1, 409)
    post(obs, 1)
    assert post(obs, 1)["replayed"]


def test_soft_limit_requires_explicit_override_and_does_not_raise_hard_limit(
    env, measured_plan
):
    _, post, _, engine, space, runner, clock = env
    d = measured_plan(task_limit=2)
    post(d)
    post(dict(permit(d, runner), allow_soft_override=True))
    with Session(engine) as db, db.begin():
        cfg = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == space, OpConfig.op_slug == "demo"
            )
        )
        cfg.bench_profile_json = {**cfg.bench_profile_json, "soft_probe_cap": 1}
    post(request(d), 1)
    assert post(request(d, "B"), 1)["action"] == "SOFT_PROBE_CAP_REACHED"
    assert post(request(d, "B", force=True), 1)["remaining"]["task"] == 0
    post(request(d, "C", force=True), 1, 409)


def test_same_execution_across_tasks_and_utc_rollover(env, measured_plan):
    _, post, _, _, _, runner, clock = env
    a, b = measured_plan(), measured_plan()
    for d in [a, b]:
        post(d)
        g = permit(d, runner)
        g["limits"]["operator"] = 1
        post(g)
    original = post(request(a), 1)
    assert post(request(b), 1)["action"] == "IN_FLIGHT_WAIT"
    post(cmd(a, "claim", attempt_id=original["attempt_id"]), 1)
    post(cmd(a, "consumed", attempt_id=original["attempt_id"], receipt="one"), 1)
    post(request(b, "B"), 1, 409)
    clock[0] += timedelta(days=1)
    assert post(request(b, "B"), 1)["action"] == "RESERVED"


def test_legacy_judge_and_plan_share_actual_space_capacity(
    env, measured_plan, monkeypatch
):
    simulated_judge(monkeypatch)
    from app.platform import judge
    from app.platform.models import JudgeSubmission, JudgeSubmitter, OpConfig

    _, post, _, engine, space, runner, clock = env
    d = measured_plan()
    post(d)
    post(permit(d, runner, 1))
    post(request(d), 1)
    monkeypatch.setattr(judge, "_utcnow", lambda: clock[0])
    with Session(engine) as db, db.begin():
        db.add(
            OpConfig(
                space_id=space,
                op_slug="other",
                display_name="Other",
                bench_profile_json={"probe_isolation": {"mode": "legacy"}},
            )
        )
        sub = JudgeSubmitter(space_id=space, label="test", kind="probe", daily_limit=10)
        db.add(sub)
        for attempt in range(1, 4):
            db.add(
                JudgeSubmission(
                    space_id=space,
                    op_slug="other",
                    action="probe",
                    target_kind="probe",
                    attempt_no=attempt,
                    total_attempts=3,
                )
            )
        db.flush()
        assert judge.poll_judge_submission(db, space, sub.id) is None
        assert all(
            x.queue_status == "queued"
            for x in db.scalars(
                select(JudgeSubmission).where(JudgeSubmission.space_id == space)
            )
        )


def test_targeted_legacy_probe_cannot_be_claimed_by_another_agent(env):
    from app.platform import command_center as cc

    c, post, h, engine, space, runner, clock = env
    with Session(engine) as db, db.begin():
        work = cc.create_task(
            db,
            space,
            op_slug="demo",
            task_kind="custom",
            title="trace",
            target_agent_id=runner,
        )
    assert dispatch_one_command_center_task(engine, task_id=UUID(work["id"]))
    path = "/api/v1/command-center/tasks/" + work["id"]
    assert c.post(path + "/ack", headers=h(1), json={}).status_code == 409
    assert c.post(path + "/claim-probe", headers=h()).status_code == 409
    assert c.post(path + "/claim-probe", headers=h(1)).status_code == 200


def test_judge_skips_only_operator_that_exhausted_its_limit(
    env, measured_plan, monkeypatch
):
    simulated_judge(monkeypatch)
    from app.platform import compute, judge
    from app.platform.models import JudgeSubmission, JudgeSubmitter, OpConfig

    _, post, _, engine, space, runner, clock = env
    d = measured_plan()
    post(d)
    grant = permit(d, runner)
    grant["limits"]["operator"] = 0
    post(grant)
    monkeypatch.setattr(judge, "_utcnow", lambda: clock[0])
    monkeypatch.setattr(
        compute, "resolve_base_tarball_and_patches", lambda *a, **kw: {}
    )
    with Session(engine) as db, db.begin():
        cfg = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == space, OpConfig.op_slug == "demo"
            )
        )
        cfg.bench_profile_json = {"probe_isolation": {"mode": "legacy"}}
        db.add(
            OpConfig(
                space_id=space,
                op_slug="other",
                display_name="Other",
                bench_profile_json={"probe_isolation": {"mode": "legacy"}},
            )
        )
        sub = JudgeSubmitter(space_id=space, label="test", kind="probe", daily_limit=10)
        db.add(sub)
        for i, slug in enumerate(("demo", "other")):
            db.add(
                JudgeSubmission(
                    space_id=space,
                    op_slug=slug,
                    action="probe",
                    target_kind="probe",
                    created_at=clock[0] + timedelta(seconds=i),
                )
            )
        db.flush()
        job = judge.poll_judge_submission(db, space, sub.id)
        assert job["op_slug"] == "other"
        assert (
            db.scalar(
                select(JudgeSubmission.queue_status).where(
                    JudgeSubmission.space_id == space, JudgeSubmission.op_slug == "demo"
                )
            )
            == "queued"
        )
