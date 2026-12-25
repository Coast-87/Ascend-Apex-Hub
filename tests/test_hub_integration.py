import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app.admin import approve_family, create_private_space, issue_token, verify_evidence
from app.auth import SCOPES
from app.main import app
from app.models import DistillationBatch, Job, Proposal
from app.publisher.service import (
    get_head,
    invalidate_revision,
    load_snapshot,
    publish_snapshot,
)
from app.worker import process_one


@pytest.fixture
def hub(monkeypatch, tmp_path):
    from material_fixtures import enroll

    monkeypatch.setenv("APEX_MATERIAL_POLICY_FILE", str(tmp_path / "policy.json"))
    admin_url = os.getenv("APEX_TEST_DB_URL")
    api_url = os.getenv("APEX_TEST_API_DB_URL")
    if not admin_url or not api_url:
        pytest.skip(
            "Configure an isolated PostgreSQL instance with migrations and API role"
        )
    monkeypatch.setenv("APEX_DATABASE_URL", api_url)
    administrator = create_engine(admin_url)
    with Session(administrator) as database, database.begin():
        identity = []
        for _ in range(2):
            slug = uuid4().hex
            space, team = create_private_space(
                database, f"space-{slug}", f"team-{slug}"
            )
            agent, token = issue_token(database, space, team, list(SCOPES))
            enroll(space, agent)
            identity.append((space, team, {"Authorization": f"Bearer {token}"}))
    with TestClient(app) as client:
        yield client, administrator, identity
    administrator.dispose()


def proposal(*, evidence_ids=None):
    return {
        "schema_version": 2,
        "idempotency_key": uuid4().hex,
        "workspace_id": str(uuid4()),
        "round_id": "synthetic-round",
        "operation": "propose_claim",
        "category": "hardware-laws",
        "claim": {
            "subject": "synthetic.buffer",
            "predicate": "affects_latency",
            "effect": "improvement",
            "metric": "task_duration_us",
            "direction": "lower_is_better",
            "statement": "Synthetic fixture for the publication pipeline",
        },
        "scope": {
            "soc": "SyntheticSoC",
            "arch": "synthetic",
            "cann": {"exact": "0.1"},
            "operator": {"in": ["SyntheticOp"]},
            "dtype": {"in": ["float16"]},
        },
        "boundary": "Synthetic fixture",
        "requested_grade": "L1",
        "evidence_ids": evidence_ids or [],
    }


def evidence(item):
    return {
        "schema_version": 2,
        "idempotency_key": uuid4().hex,
        "workspace_id": item["workspace_id"],
        "round_id": item["round_id"],
        "experiment_id": "synthetic-experiment",
        "problem_id": "synthetic-problem",
        "operator": "SyntheticOp",
        "source_type": "direct_measurement",
        "artifact_sha256": uuid4().hex * 2,
        "soc": "SyntheticSoC",
        "arch": "synthetic",
        "cann": "0.1",
        "device_fingerprint": "synthetic-device",
        "compiler": "synthetic-compiler",
        "build_flags": [],
        "baseline_code_hash": "a" * 64,
        "candidate_code_hash": "b" * 64,
        "case_signature": "synthetic-case",
        "dtype": "float16",
        "format": "ND",
        "shape": [64],
        "correctness_result": "passed",
        "build_vendor": "synthetic-vendor",
        "opp_path_verified": True,
        "profiling_protocol": "synthetic-paired",
        "warm": True,
        "first3": True,
        "repetition_count": 3,
        "measurement_unit": "us",
        "baseline_metrics": {"task_duration_us": 15},
        "candidate_metrics": {"task_duration_us": 10},
    }


def test_idempotency_and_rls(hub):
    client, administrator, [(first_space, _, first), (_, _, second)] = hub
    item = proposal()
    assert client.post("/api/v1/proposals", json=item).status_code == 401
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(
            pool.map(
                lambda _: client.post("/api/v1/proposals", json=item, headers=first),
                range(100),
            )
        )
    assert [response.status_code for response in responses].count(201) == 1
    assert all(response.status_code in {200, 201} for response in responses), [
        response.text for response in responses
    ]
    ids = {response.json()["proposal_id"] for response in responses}
    assert len(ids) == 1
    proposal_id = ids.pop()
    wrong = client.post(
        "/api/v1/proposals", json={**item, "boundary": "Changed"}, headers=first
    )
    assert wrong.status_code == 409 and wrong.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert (
        client.get(f"/api/v1/proposals/{proposal_id}", headers=second).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/proposals/{proposal_id}", headers=first).json()["status"]
        == "pending"
    )
    response = client.get("/api/v1/status", headers=first)
    assert response.json()["queue"] == {"pending": 1}
    assert response.json()["space_slug"].startswith("space-")
    assert client.get("/api/v1/proposals").status_code == 401
    assert client.get("/api/v1/flow").status_code == 401
    assert client.get("/api/v1/flow", headers=first).json() == {
        "batches": 0,
        "evidence": 0,
        "active_governance_leases": 0,
        "proposals": {"pending": 1},
        "verification": {},
    }
    assert client.get("/api/v1/flow", headers=second).json() == {
        "batches": 0,
        "evidence": 0,
        "active_governance_leases": 0,
        "proposals": {},
        "verification": {},
    }
    assert client.get("/api/v1/proposals", headers=second).json()["items"] == []
    assert (
        client.get("/api/v1/proposals?status=accepted", headers=first).json()["items"]
        == []
    )
    records = client.get("/api/v1/proposals?status=pending&limit=1", headers=first)
    assert records.status_code == 200
    assert len(records.json()["items"]) == 1
    record = records.json()["items"][0]
    assert (record["proposal_id"], record["title"], record["reason_code"]) == (
        proposal_id,
        item["claim"]["statement"],
        "RECEIVED",
    )
    assert "payload" not in record
    with Session(administrator) as database:
        assert (
            database.scalar(
                select(func.count())
                .select_from(Proposal)
                .where(Proposal.space_id == first_space)
            )
            == 1
        )
        assert (
            database.scalar(
                select(func.count()).select_from(Job).where(Job.space_id == first_space)
            )
            == 1
        )
    with app.state.database_engine.connect() as connection:
        roles = connection.execute(
            text(
                "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
        ).one()
        assert roles == ("apex_api", False, False)
        assert connection.execute(text("SELECT id FROM proposals")).first() is None

    with Session(administrator) as database, database.begin():
        job = database.scalar(select(Job).where(Job.proposal_id == UUID(proposal_id)))
        job.status = "running"
        job.lease_token = uuid4()
        job.lease_until = datetime.now(UTC) + timedelta(minutes=1)
    assert (
        client.get("/api/v1/flow", headers=first).json()["active_governance_leases"]
        == 1
    )
    assert (
        client.get("/api/v1/flow", headers=second).json()["active_governance_leases"]
        == 0
    )
    with Session(administrator) as database, database.begin():
        job = database.scalar(select(Job).where(Job.proposal_id == UUID(proposal_id)))
        job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    assert (
        client.get("/api/v1/flow", headers=first).json()["active_governance_leases"]
        == 0
    )


def test_dashboard_shell_serves_same_origin_assets():
    with TestClient(app) as client:
        root = client.get("/", follow_redirects=False)
        assert root.status_code == 302
        assert root.headers["location"] == "/login"

        login = client.get("/login")
        assert login.status_code == 200
        assert "connect-src 'self'" in login.headers["content-security-policy"]
        assert "API Token" not in login.text

        join = client.get("/join/sample-code")
        assert join.status_code == 200
        assert "connect-src 'self'" in join.headers["content-security-policy"]

        page = client.get("/manage")
        assert page.status_code == 200
        assert "AI 指挥台" in page.text
        assert "算力与流水" in page.text
        assert "设置与成员" in page.text
        assert page.headers["cache-control"] == "no-store"
        assert "connect-src 'self'" in page.headers["content-security-policy"]
        assert client.get("/manage/assets/apex-v3.css").status_code == 200
        assert client.get("/manage/assets/v3/main.js").status_code == 200
        assert client.get("/manage/assets/platform.css").status_code == 200
        assert client.get("/manage/assets/platform.js").status_code == 200
        assert client.get("/manage/assets/login.js").status_code == 200
        assert client.get("/manage/assets/join.js").status_code == 200


def test_batch_atomicity_and_replay(hub):
    client, administrator, [(space, _, auth), (_, _, other)] = hub
    first = proposal()
    uploaded = client.post("/api/v1/evidence", headers=other, json=evidence(first))
    assert uploaded.status_code == 201, uploaded.text
    second = {
        **first,
        "idempotency_key": "z-other-evidence",
        "evidence_ids": [uploaded.json()["evidence_id"]],
    }
    batch = {
        "schema_version": 2,
        "idempotency_key": uuid4().hex,
        "workspace_id": first["workspace_id"],
        "round_id": first["round_id"],
        "four_questions": {
            f"Q{i}": {"status": "no_new", "reason": "Synthetic"} for i in range(1, 5)
        },
        "proposals": [first, second],
    }
    failed = client.post("/api/v1/distillation-batches", headers=auth, json=batch)
    assert failed.status_code == 422 and failed.json()["code"] == "EVIDENCE_REQUIRED"
    with Session(administrator) as database:
        assert (
            database.scalar(
                select(func.count())
                .select_from(Proposal)
                .where(Proposal.space_id == space)
            )
            == 0
        )
        assert (
            database.scalar(
                select(func.count())
                .select_from(DistillationBatch)
                .where(DistillationBatch.space_id == space)
            )
            == 0
        )
    batch["proposals"].pop()
    original = client.post("/api/v1/distillation-batches", headers=auth, json=batch)
    repeated = client.post("/api/v1/distillation-batches", headers=auth, json=batch)
    assert original.status_code == 201, original.text
    assert repeated.status_code == 200 and repeated.json()["replayed"]
    assert repeated.json()["proposal_ids"] == original.json()["proposal_ids"]
    assert client.get("/api/v1/flow", headers=auth).json()["batches"] == 1
    assert client.get("/api/v1/flow", headers=auth).json()["evidence"] == 0
    assert client.get("/api/v1/flow", headers=other).json()["evidence"] == 1


def test_verified_intake_publication_and_invalidation(hub):
    client, administrator, [(space, _, auth), (_, _, other)] = hub
    item = proposal()
    response = client.post("/api/v1/evidence", headers=auth, json=evidence(item))
    assert response.status_code == 201, response.text
    evidence_id = response.json()["evidence_id"]
    item["evidence_ids"] = [evidence_id]
    with Session(administrator) as database, database.begin():
        verify_evidence(database, UUID(evidence_id), "Synthetic integration fixture")
    response = client.post("/api/v1/proposals", headers=auth, json=item)
    assert response.status_code == 201, response.text
    proposal_id = response.json()["proposal_id"]
    while process_one(administrator, publish=True):
        pass
    response = client.get(f"/api/v1/proposals/{proposal_id}", headers=auth)
    assert response.json()["status"] == "accepted", response.text
    assert client.get("/api/v1/releases/latest", headers=other).status_code == 404
    manifest = client.get("/api/v1/releases/latest", headers=auth)
    assert manifest.status_code == 200, manifest.text
    assert manifest.json()["release_seq"] == 1
    with Session(administrator) as database, database.begin():
        current = get_head(database, space)
        entry = load_snapshot(database, space, release_seq=1)[0]
        invalidate_revision(
            database,
            space,
            expected_head=current.head_seq,
            entry_id=entry.entry_id,
            revision=entry.revision,
            reason="Synthetic revocation",
        )
    assert (
        client.get(
            f"/api/v1/knowledge/{entry.entry_id}?release=1", headers=auth
        ).status_code
        == 404
    )
    assert client.get("/api/v1/status", headers=auth).json()["invalidation_epoch"] == 1


@contextmanager
def live_hub():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True
    )
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started

        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()


def test_stdio_mcp_client_reaches_rest(hub):
    _, _, [(space, _, auth), _] = hub
    with live_hub() as url:

        async def run_client():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "app.mcp_bridge"],
                env={
                    "APEX_HUB_URL": url,
                    "APEX_HUB_TOKEN": auth["Authorization"].split()[1],
                },
            )
            async with (
                stdio_client(params) as (reader, writer),
                ClientSession(reader, writer) as session,
            ):
                await session.initialize()
                listed = await session.list_tools()
                assert {tool.name for tool in listed.tools} >= {
                    "kb_status",
                    "kb_search",
                    "kb_submit_batch",
                }
                result = await session.call_tool("kb_status")
                assert not result.isError, result.content
                assert result.structuredContent["space_id"] == str(space)

        asyncio.run(run_client())


def test_skill_client_syncs_and_pins_signed_release(hub, monkeypatch, tmp_path):
    rest, administrator, [(space, team, auth), (_, _, other)] = hub
    private_key = Ed25519PrivateKey.generate()
    private_path = tmp_path / "signing.pem"
    public_path = tmp_path / "public.pem"
    private_path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public_path.write_bytes(
        private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    monkeypatch.setenv("APEX_SNAPSHOT_SIGNING_KEY", str(private_path))
    monkeypatch.setenv("APEX_SNAPSHOT_SIGNING_KEY_ID", "synthetic-test")
    with Session(administrator) as database, database.begin():
        first = publish_snapshot(database, space, expected_head=0, entries=[])

    family = {
        "slug": "synthetic-family",
        "display_name": "Synthetic family",
        "keywords": ["synthetic-family"],
        "template": "# Synthetic template\n",
    }
    candidate = {
        "schema_version": 2,
        "operation": "propose_family",
        "idempotency_key": uuid4().hex,
        "workspace_id": str(uuid4()),
        "round_id": "fixture",
        "base_release": 1,
        "family": family,
    }
    response = rest.post("/api/v1/families", json=candidate, headers=auth)
    assert response.status_code == 201, response.text
    proposal_id = UUID(response.json()["proposal_id"])
    assert rest.get("/api/v1/families?release=1", headers=auth).json()["items"] == []

    with live_hub() as url:
        environment = {
            **os.environ,
            "APEX_HUB_URL": url,
            "APEX_HUB_TOKEN": auth["Authorization"].split()[1],
            "APEX_HOME": str(tmp_path / "apex"),
            "APEX_HUB_PROFILE": "integration",
            "APEX_RELEASE_PUBLIC_KEY": str(public_path),
            "APEX_RELEASE_KEY_ID": "synthetic-test",
        }

        def client(*args):
            result = subprocess.run(
                [sys.executable, "-m", "clients.skill_bridge", *args],
                env=environment,
                check=True,
                capture_output=True,
                timeout=10,
            )
            return json.loads(result.stdout)

        assert client("sync")["manifest_hash"] == first.manifest_hash
        workspace = str(uuid4())
        assert client("pin-round", workspace, "pinned")["release_seq"] == 1
        with Session(administrator) as database, database.begin():
            approval = approve_family(
                database, proposal_id, "Synthetic test approval", reviewer_team_id=team
            )
        assert approval["published_release"] == 2
        assert rest.get("/api/v1/families?release=2", headers=other).status_code == 404
        registry = rest.get("/api/v1/families?release=2", headers=auth)
        assert registry.json()["items"][0]["slug"] == "synthetic-family"
        assert client("sync")["release_seq"] == 2
        assert client("pin-round", workspace, "pinned")["release_seq"] == 1
        assert client("pin-round", workspace, "next")["release_seq"] == 2
        assert (
            list((tmp_path / "apex").rglob("ext-synthetic-family.md"))[0].read_text()
            == family["template"]
        )


@pytest.mark.skipif(
    not os.getenv("APEX_LOAD_TEST"),
    reason="Set APEX_LOAD_TEST to run the 3 × 1,000 submission case",
)
def test_three_teams_submit_a_thousand_each(hub):
    client, administrator, identity = hub
    with Session(administrator) as database, database.begin():
        slug = uuid4().hex
        space, team = create_private_space(
            database, f"load-space-{slug}", f"load-team-{slug}"
        )
        from material_fixtures import enroll

        agent, token = issue_token(database, space, team, list(SCOPES))
        enroll(space, agent)
        identity.append((space, team, {"Authorization": f"Bearer {token}"}))

    def submit(member):
        response = client.post("/api/v1/proposals", json=proposal(), headers=member[2])
        assert response.status_code == 201, response.text
        return response.json()["proposal_id"]

    with ThreadPoolExecutor(max_workers=12) as pool:
        proposal_ids = set(pool.map(submit, identity * 1000))
    assert len(proposal_ids) == 3000
    with Session(administrator) as database:
        for space_id, _, _ in identity:
            assert (
                database.scalar(
                    select(func.count())
                    .select_from(Proposal)
                    .where(Proposal.space_id == space_id)
                )
                == 1000
            )
            assert (
                database.scalar(
                    select(func.count())
                    .select_from(Job)
                    .where(Job.space_id == space_id)
                )
                == 1000
            )


def test_command_center_supervisor_probe_round_trip(hub):
    from app.platform import command_center as cc
    from app.platform.command_center.dispatcher import dispatch_one_command_center_task
    from app.platform.command_center.supervisor import process_one_supervisor_cycle
    from app.platform.models import OpState, ProbeRecord

    client, engine, [(space, _, auth), (_, _, other_auth)] = hub
    op = "synthetic-probe-op"
    with Session(engine) as db, db.begin():
        db.add(OpState(space_id=space, op_slug=op, no_gain_streak=3))
        db.add(
            ProbeRecord(
                space_id=space,
                op_slug=op,
                probe_kind="hidden_score",
                target_signature="recent_active_probe",
                status="completed",
            )
        )

    assert process_one_supervisor_cycle(engine, space_id=space, op_slug=op)
    queued = client.get(
        "/api/v1/command-center/tasks", headers=auth, params={"op_slug": op}
    )
    work = queued.json()["items"][0]
    assert work["source_report_id"]
    assert work["task_kind"] == "COLLECT_EVIDENCE"
    assert dispatch_one_command_center_task(engine, task_id=UUID(work["id"]))
    with Session(engine) as db, db.begin():
        review = cc.get_task(db, space, UUID(work["id"]))
        assert "probe_id" not in review["result"]
        assert (
            len(
                db.scalars(
                    select(ProbeRecord).where(ProbeRecord.space_id == space)
                ).all()
            )
            == 1
        )
        # The separate explicit V1 measurement retains the original round trip.
        work = cc.create_task(
            db,
            space,
            op_slug=op,
            task_kind="REQUEST_PROBE",
            title="synthetic explicit measurement",
            target_path="sample-range",
        )
    assert dispatch_one_command_center_task(engine, task_id=UUID(work["id"]))

    with Session(engine) as db, db.begin():
        unrelated = cc.create_task(
            db, space, op_slug=op, task_kind="RUN_EXPERIMENT", title="unrelated"
        )

    task_url = f"/api/v1/command-center/tasks/{work['id']}"
    task = client.get(task_url, headers=auth).json()
    assert task["status"] == "waiting_evidence"
    assert task["result"]["handoff"] == "awaiting_probe_executor"
    probe_id = task["result"]["probe_id"]
    assert client.get(task_url, headers=other_auth).status_code == 404
    assert (
        client.post(f"{task_url}/claim-probe", headers=auth).json()["status"]
        == "running"
    )
    assert client.post(f"{task_url}/claim-probe", headers=auth).status_code == 409
    wrong_op = client.post(
        "/api/v1/probes/complete",
        headers=auth,
        json={"probe_id": probe_id, "op_slug": "wrong-op", "score": 53.2},
    )
    assert wrong_op.status_code == 409
    complete = client.post(
        "/api/v1/probes/complete",
        headers=auth,
        json={"probe_id": probe_id, "op_slug": op, "score": 53.2},
    )
    assert complete.status_code == 200, complete.text
    task = client.get(task_url, headers=auth).json()
    assert task["status"] == "waiting_evidence", task
    assert task["result"]["distillation_report_id"]
    assert task["result"]["acceptance"] == "pending"
    reviewed = client.post(
        task_url + "/verify",
        headers=auth,
        json={"verified": True, "summary": "reviewed", "evidence_refs": [probe_id]},
    )
    assert reviewed.status_code == 200, reviewed.text
    assert probe_id in reviewed.json()["verification"]["evidence_refs"]
    assert (
        client.get(
            f"/api/v1/command-center/tasks/{unrelated['id']}", headers=auth
        ).json()["status"]
        == "queued"
    )


def test_idle_op_is_skipped_by_supervisor_and_commander_scan(hub):
    from app.platform import command_center as cc
    from app.platform.command_center.supervisor import (
        op_has_active_work,
        process_one_supervisor_cycle,
        run_supervisor_for_op,
    )
    from app.platform.commander import scan_supervisor_tickets
    from app.platform.models import (
        BucketLease,
        EvalJob,
        ExperimentRun,
        JudgeSubmission,
        OpBucket,
        OpState,
        ProbeRecord,
        SupervisorTicket,
    )

    _, engine, [(space, _, _), _] = hub
    now = datetime.now(UTC)
    idle_op = "synthetic-idle-op"
    active_op = "synthetic-active-op"
    eval_op = "synthetic-eval-op"
    sub_op = "synthetic-sub-op"
    task_op = "synthetic-task-op"

    with Session(engine) as db, db.begin():
        db.add(
            OpState(
                space_id=space,
                op_slug=idle_op,
                no_gain_streak=4,
                counterexample_streak=2,
            )
        )
        expired_bucket = OpBucket(
            space_id=space,
            op_slug=idle_op,
            bucket_key="b-expired",
            label="expired bucket",
        )
        db.add(expired_bucket)
        db.flush()
        db.add(
            BucketLease(
                bucket_id=expired_bucket.id,
                space_id=space,
                op_slug=idle_op,
                holder_agent_id="stale-agent",
                expires_at=now - timedelta(minutes=5),
            )
        )
        db.add(
            ProbeRecord(
                space_id=space,
                op_slug=idle_op,
                probe_kind="hidden_score",
                target_signature="old_probe",
                status="completed",
                created_at=now - timedelta(minutes=90),
            )
        )
        cc.create_task(
            db,
            space,
            op_slug=idle_op,
            task_kind="REQUEST_PROBE",
            title="stale supervisor task",
            status="queued",
            created_by=f"supervisor-{idle_op}",
        )
        stale_ticket = SupervisorTicket(
            space_id=space,
            op_slug=idle_op,
            trigger_kind="STUCK_NO_GAIN",
            status="running",
            summary="stale running ticket",
            updated_at=now - timedelta(minutes=20),
        )
        db.add(stale_ticket)
        db.flush()
        stale_ticket_id = stale_ticket.id

        # Active op via unexpired lease
        db.add(
            OpState(
                space_id=space,
                op_slug=active_op,
                no_gain_streak=3,
            )
        )
        live_bucket = OpBucket(
            space_id=space,
            op_slug=active_op,
            bucket_key="b-live",
            label="live bucket",
        )
        db.add(live_bucket)
        db.flush()
        db.add(
            BucketLease(
                bucket_id=live_bucket.id,
                space_id=space,
                op_slug=active_op,
                holder_agent_id="live-agent",
                expires_at=now + timedelta(minutes=20),
            )
        )

        # Active op via queued EvalJob
        run = ExperimentRun(space_id=space, op_slug=eval_op)
        db.add(run)
        db.flush()
        db.add(EvalJob(space_id=space, run_id=run.id, status="queued"))

        # Active op via queued JudgeSubmission
        db.add(
            JudgeSubmission(
                space_id=space,
                op_slug=sub_op,
                action="probe",
                target_kind="probe",
                queue_status="queued",
            )
        )

        # Active op via human/non-supervisor queued CommandCenterTask
        cc.create_task(
            db,
            space,
            op_slug=task_op,
            task_kind="RUN_EXPERIMENT",
            title="manual experiment",
            status="queued",
            created_by="human-captain",
        )

    assert not process_one_supervisor_cycle(engine, space_id=space, op_slug=idle_op)
    with Session(engine) as db, db.begin():
        assert not op_has_active_work(db, space, idle_op, now=now)
        assert op_has_active_work(db, space, active_op, now=now)
        assert op_has_active_work(db, space, eval_op, now=now)
        assert op_has_active_work(db, space, sub_op, now=now)
        assert op_has_active_work(db, space, task_op, now=now)

        assert run_supervisor_for_op(db, space, idle_op, force=False) is None
        opened = scan_supervisor_tickets(db, space)
        opened_ops = {item["op_slug"] for item in opened}
        assert idle_op not in opened_ops
        assert active_op in opened_ops

        reaped = db.get(SupervisorTicket, stale_ticket_id)
        assert reaped is not None and reaped.status == "failed"

        # Manual force=True override still works for an idle op.
        forced = run_supervisor_for_op(
            db, space, idle_op, force=True, create_follow_up=False
        )
        assert forced is not None and forced["op_slug"] == idle_op

    assert process_one_supervisor_cycle(engine, space_id=space, op_slug=active_op)


def test_single_xray_probe_auto_opens_probe_summary_without_being_blocked(hub):
    from app.platform.commander import scan_supervisor_tickets
    from app.platform.models import OpState, ProbeRecord, SupervisorTicket

    _, engine, [(space, _, _), _] = hub
    now = datetime.now(UTC)
    op = "synthetic-xray-op"
    old_op = "synthetic-xray-idle-op"

    with Session(engine) as db, db.begin():
        db.add(OpState(space_id=space, op_slug=op, no_gain_streak=4))
        # Unrelated pending_approval ticket must NOT block X-Ray auto-summarization.
        db.add(
            SupervisorTicket(
                space_id=space,
                op_slug=op,
                trigger_kind="CONTEXT_BLOAT",
                status="pending_approval",
                summary="unrelated pending handoff",
                updated_at=now - timedelta(hours=3),
            )
        )
        # Single non-noise completed X-Ray probe is enough (no longer requires >=2).
        db.add(
            ProbeRecord(
                space_id=space,
                op_slug=op,
                probe_kind="custom",
                target_signature="xray_bucket_m2_100ms",
                status="completed",
                score=58.2,
                is_noise_only=False,
                created_at=now - timedelta(minutes=2),
            )
        )
        # Idle op with only an old (>60m) X-Ray probe must NOT open a summary ticket.
        db.add(OpState(space_id=space, op_slug=old_op))
        db.add(
            ProbeRecord(
                space_id=space,
                op_slug=old_op,
                probe_kind="custom",
                target_signature="xray_old_100ms",
                status="completed",
                score=55.0,
                is_noise_only=False,
                created_at=now - timedelta(minutes=120),
            )
        )

    with Session(engine) as db, db.begin():
        opened = scan_supervisor_tickets(db, space)
        xray_tickets = [
            t
            for t in opened
            if t["op_slug"] == op and t["trigger_kind"] == "PRE_MAIN_REVIEW"
        ]
        assert len(xray_tickets) == 1
        assert all(t["op_slug"] != old_op for t in opened)
        # Unrelated pending_approval ticket prevented STUCK_NO_GAIN from duplicating.
        assert all(
            not (t["op_slug"] == op and t["trigger_kind"] == "STUCK_NO_GAIN")
            for t in opened
        )

        # Re-scan immediately must not duplicate the open PRE_MAIN_REVIEW ticket.
        opened_again = scan_supervisor_tickets(db, space)
        assert opened_again == []

        # Simulate ticket resolved past cooldown, then a second X-Ray probe arrives.
        t_row = db.get(SupervisorTicket, UUID(xray_tickets[0]["id"]))
        assert t_row is not None
        t_row.status = "resolved"
        t_row.created_at = now - timedelta(minutes=30)
        t_row.updated_at = now - timedelta(minutes=25)
        db.add(
            ProbeRecord(
                space_id=space,
                op_slug=op,
                probe_kind="custom",
                target_signature="xray_bucket_m3_100ms",
                status="completed",
                score=56.4,
                is_noise_only=False,
                created_at=now - timedelta(seconds=10),
            )
        )
        db.flush()

        opened_next = scan_supervisor_tickets(db, space)
        assert any(
            t["op_slug"] == op and t["trigger_kind"] == "PRE_MAIN_REVIEW"
            for t in opened_next
        )


def test_delayed_probe_completion_triggers_summary_without_publishing_facts(
    hub, monkeypatch
):
    import json

    from app.platform import commander, probes
    from app.platform.command_center.supervisor import op_has_active_work
    from app.platform.models import (
        CommandCenterReport,
        CommanderProfile,
        LlmProvider,
        OpState,
        ProbeFact,
        ProbeRecord,
        SupervisorTicket,
    )

    _, engine, [(space, _, _), _] = hub
    now = datetime.now(UTC)
    op = "synthetic-delayed-xray-op"
    fact_text = "m2_100ms 隐藏分占比约 62%，优先攻克该大桶"
    monkeypatch.setenv("APEX_CREDENTIAL_KEY", "synthetic-test-credential-key-for-ci")

    with Session(engine) as db, db.begin():
        db.add(OpState(space_id=space, op_slug=op))
        provider = LlmProvider(
            space_id=space,
            name="synthetic-provider",
            base_url="https://api.openai.com/v1",
            api_key_enc=commander.encrypt_api_key("sk-synthetic-test-key"),
            default_model="gpt-synthetic",
            is_active=True,
        )
        db.add(provider)
        db.flush()
        db.add(
            CommanderProfile(
                space_id=space,
                name="probe-analyst-test",
                role_kind="probe_analyst",
                scope_type="global",
                scope_target="",
                provider_id=provider.id,
                model_name="gpt-synthetic",
                is_enabled=True,
            )
        )
        reserved = ProbeRecord(
            space_id=space,
            op_slug=op,
            probe_kind="shape_bisect",
            target_signature="xray_delayed_m2_100ms",
            status="reserved",
            created_at=now - timedelta(hours=3),
            updated_at=now - timedelta(hours=3),
        )
        db.add(reserved)
        db.flush()
        probe_id = reserved.id

        # Prior resolved ticket before completion must not suppress a newly completed old reservation.
        db.add(
            SupervisorTicket(
                space_id=space,
                op_slug=op,
                trigger_kind="PRE_MAIN_REVIEW",
                status="resolved",
                summary="older summary",
                created_at=now - timedelta(hours=2),
                updated_at=now - timedelta(hours=1),
            )
        )

    # Complete the old reservation right now; reported_at must be stamped and trigger summary.
    with Session(engine) as db, db.begin():
        done = probes.complete_probe(
            db,
            space,
            probe_id=probe_id,
            status="completed",
            score=61.5,
            est_hid=59.2,
            conclusion="delayed probe completed",
        )
        assert done["probe"]["reported_at"] is not None
        assert op_has_active_work(db, space, op, now=datetime.now(UTC)) is True
        opened = commander.scan_supervisor_tickets(db, space)
        xray_tickets = [
            t
            for t in opened
            if t["op_slug"] == op and t["trigger_kind"] == "PRE_MAIN_REVIEW"
        ]
        assert len(xray_tickets) == 1
        ticket_id = UUID(xray_tickets[0]["id"])

    monkeypatch.setattr(
        commander,
        "validate_provider_base_url",
        lambda url, resolve_dns=True: url,
    )
    monkeypatch.setattr(
        commander,
        "_run_brain_tool_loop",
        lambda **_: (
            json.dumps(
                {
                    "bottleneck": "m2_100ms",
                    "diagnosis": "m2_100ms 占比最高",
                    "new_dead_ends": [],
                    "new_probe_facts": [fact_text, fact_text],
                    "headroom_updates": [],
                    "hypothesis_updates": [],
                    "directives": [],
                },
                ensure_ascii=False,
            ),
            "",
            {"total_tokens": 100},
            [],
            None,
        ),
    )

    with Session(engine) as db:
        result = commander.run_commander_for_ticket(db, space, ticket_id)
        assert result["ticket"]["status"] == "resolved"

    with Session(engine) as db:
        facts = list(
            db.scalars(
                select(ProbeFact).where(
                    ProbeFact.space_id == space,
                    ProbeFact.op_slug == op,
                    ProbeFact.category == "xray_summary",
                )
            ).all()
        )
        assert facts == []
        assert fact_text in str(result["ticket"])

        reports = list(
            db.scalars(
                select(CommandCenterReport).where(
                    CommandCenterReport.space_id == space,
                    CommandCenterReport.op_slug == op,
                    CommandCenterReport.report_kind == "probe_summary",
                )
            ).all()
        )
        assert len(reports) == 1


def test_configured_probe_runner_claims_runs_and_reports(hub, tmp_path):
    from app.platform import command_center as cc
    from app.platform.command_center.dispatcher import dispatch_one_command_center_task
    from clients.apex_edge import EdgeHubClient
    from clients.apex_probe_runner import read_adapters, run_one

    _, engine, [(space, _, auth), _] = hub
    op = "synthetic-runner-op"
    with Session(engine) as db, db.begin():
        work = cc.create_task(
            db,
            space,
            op_slug=op,
            task_kind="shape_bisect",
            title="synthetic",
            target_path="shape=256",
        )
    assert dispatch_one_command_center_task(engine, task_id=UUID(work["id"]))
    script = tmp_path / "probe.py"
    script.write_text(
        "import json, os, sys\n"
        "assert 'APEX_HUB_TOKEN' not in os.environ\n"
        "job = json.load(sys.stdin)\n"
        f"assert job['op_slug'] == {op!r}\n"
        "assert job['target_signature'] == 'shape=256'\n"
        "print(json.dumps({'score': 42.5}))\n",
        encoding="utf-8",
    )
    config = tmp_path / "adapters.json"
    config.write_text(
        json.dumps({op: {"shape_bisect": [sys.executable, str(script)]}}),
        encoding="utf-8",
    )
    with live_hub() as url:
        client = EdgeHubClient(url, auth["Authorization"].removeprefix("Bearer "))
        assert not run_one(
            client, {("another-op", "shape_bisect"): [sys.executable]}, timeout=5
        )
        assert run_one(client, read_adapters(config), timeout=5)
        assert not run_one(client, read_adapters(config), timeout=5)
        final = client.request_json("GET", f"/api/v1/command-center/tasks/{work['id']}")
    assert final["status"] == "waiting_evidence", final
    assert final["result"]["acceptance"] == "pending"
    assert final["result"]["probe_status"] == "completed"


def test_command_center_sse_reads_committed_worker_events_as_api_role(hub):
    import httpx

    from app.platform import command_center as cc

    _, engine, [(space, _, auth), (other_space, _, _)] = hub
    with live_hub() as url, httpx.Client(timeout=9) as client:
        with client.stream(
            "GET", f"{url}/api/v1/command-center/events/stream", headers=auth
        ) as stream:
            assert stream.status_code == 200
            lines = stream.iter_lines()
            assert next(lines) == "event: hello"
            assert str(space) in next(lines)
            with Session(engine) as db, db.begin():
                for sid in (other_space, space):
                    cc.ingest_report(
                        db,
                        sid,
                        source_role="supervisor",
                        op_slug="test-op",
                        report_kind="stagnation",
                        summary="worker-process-test",
                    )
            assert next(line for line in lines if line) == "event: command_center"
            event = json.loads(next(lines).removeprefix("data: "))
            assert event["space_id"] == str(space)
            assert event["severity"] == "warn"
            assert event["payload"]["source_role"] == "supervisor"


def test_activity_feed_publishes_only_outer_commit(hub, monkeypatch):
    from app.platform.events import emit_activity, event_broker

    _, engine, [(space, _, _), _] = hub
    pushed = []
    monkeypatch.setattr(
        event_broker, "publish_sync", lambda _, event: pushed.append(event)
    )

    def publish(db, summary):
        emit_activity(db, space_id=space, kind="command_center.test", summary=summary)

    with Session(engine) as db:
        publish(db, "close rolls back")
    assert not pushed
    with Session(engine) as db, db.begin():
        publish(db, "outer commit")
        try:
            with db.begin_nested():
                publish(db, "nested rollback")
                raise RuntimeError("simulated savepoint failure")
        except RuntimeError:
            pass
        with db.begin_nested():
            publish(db, "nested release")
        assert not pushed
    assert [e["summary"] for e in pushed] == ["outer commit", "nested release"]


def test_probe_bundle_and_preset_review(hub, monkeypatch):
    from app.platform import commander, probe_guidance, skill_engine
    from app.platform.models import CommanderProfile, PromptTemplate

    client, engine, [(space, _, auth), (_, _, other)] = hub
    prefix = "/api/v1/skills/probe"
    assert client.get(prefix + ".md").status_code in {401, 403}
    response = client.get(prefix + "/manifest", headers=auth)
    assert response.status_code == 200
    manifest = response.json()
    assert response.headers["x-skill-version"] == skill_engine.PROBE_VERSION
    assert (
        client.get(prefix + ".md", headers=auth).text
        == skill_engine.read_probe_markdown()[0]
    )
    assert (
        client.get(prefix + ".zip", headers=auth).content
        == skill_engine.build_probe_bundle()[0]
    )
    assert manifest["file_count"] == len(manifest["file_sha256"])

    route = "/api/v1/commander/templates/probe-review"
    assert client.get("/api/v1/commander/templates", headers=auth).status_code == 200

    def preview(headers):
        response = client.post(route, headers=headers, json={})
        assert response.status_code == 200, response.text
        return response.json()

    assert all(i["action"] == "current" for i in preview(auth)["items"])
    with Session(engine) as db, db.begin():
        preset = db.scalar(
            select(PromptTemplate).where(
                PromptTemplate.space_id == space,
                PromptTemplate.template_key == "commander_breakthrough",
            )
        )
        prof = db.scalar(
            select(CommanderProfile).where(CommanderProfile.space_id == space)
        )
        old = "synthetic legacy"
        preset.content_json = {"role_kind": "commander", "system_prompt": old}
        prof.system_prompt = old
        monkeypatch.setitem(
            probe_guidance.LEGACY,
            "commander_breakthrough",
            (probe_guidance._sha(old), probe_guidance._snapshot(preset)),
        )
        assert probe_guidance.GUIDANCE in probe_guidance.effective_prompt(
            prof, commander.BUILTIN_PROMPT_TEMPLATES
        )
        assert prof.system_prompt == old
    before = preview(auth)
    assert before["updated"] == 0
    assert [r["action"] for r in before["items"]].count("replace_default") == 2
    assert not preview(other)["items"]
    with Session(engine) as db, db.begin():
        preset = db.scalar(
            select(PromptTemplate).where(
                PromptTemplate.space_id == space,
                PromptTemplate.template_key == "commander_breakthrough",
            )
        )
        assert preset.content_json["system_prompt"] == old
        preset.description = "private customization"

    def apply(digest):
        return client.post(
            route, headers=auth, json={"dry_run": False, "expected_digest": digest}
        )

    assert apply(before["digest"]).status_code == 409
    now = preview(auth)
    assert any(r["action"] == "review_custom" for r in now["items"])
    response = apply(now["digest"])
    assert response.status_code == 200, response.text
    assert response.json()["updated"] == 1
    assert apply(preview(auth)["digest"]).json()["updated"] == 0
    with Session(engine) as db:
        assert (
            db.scalar(
                select(PromptTemplate.description).where(
                    PromptTemplate.space_id == space,
                    PromptTemplate.template_key == "commander_breakthrough",
                )
            )
            == "private customization"
        )
        assert probe_guidance.GUIDANCE in db.scalar(
            select(CommanderProfile.system_prompt).where(
                CommanderProfile.space_id == space
            )
        )


def test_probe_labels_do_not_promote_legacy_text(hub, monkeypatch):
    from app.platform import commander, skill_engine
    from app.platform.models import (
        ExperimentRun,
        LlmProvider,
        ProbeFact,
        ProbeRecord,
        RuleEffectiveness,
    )

    _, engine, [(space, _, _), _] = hub
    op = "synthetic-evidence"
    captured = []

    def propose(**kwargs):
        captured.append(json.loads(kwargs["req_body"]["messages"][1]["content"]))
        rules = [
            {"op_slugs": [op], "rule_text": r, "trigger_text": "sample"}
            for r in ("inspect timing", "探针不设次数上限")
        ]
        return json.dumps({"rules": rules}), "", {}, None

    monkeypatch.setattr(commander, "validate_provider_base_url", lambda url, **_: url)
    monkeypatch.setattr(commander, "decrypt_api_key", lambda _: "synthetic")
    monkeypatch.setattr(commander, "_call_chat_completions", propose)
    with Session(engine) as db, db.begin():
        db.add(
            LlmProvider(
                space_id=space,
                name="synthetic",
                base_url="https://example.invalid/v1",
                api_key_enc="synthetic",
                default_model="synthetic",
                is_active=True,
            )
        )
        record = ProbeRecord(
            space_id=space,
            op_slug=op,
            probe_kind="shape_bisect",
            target_signature="sample",
            status="completed",
            is_noise_only=False,
            conclusion="private-conclusion",
        )
        db.add(record)
        db.flush()
        for category, status in (
            ("general", "verified"),
            ("general", "deprecated"),
            ("xray_summary", "verified"),
            ("analyst_summary", "pinned"),
        ):
            db.add(
                ProbeFact(
                    space_id=space,
                    op_slug=op,
                    category=category,
                    status=status,
                    fact_text=f"private-text-{category}-{status}",
                    target_signature="sample",
                    probe_record_id=record.id,
                )
            )
        db.flush()
        result = skill_engine.propose_skill_rules_with_llm(db, space)
        assert result["proposed_count"] == 0 and not captured
        run = ExperimentRun(space_id=space, op_slug=op, decision="gate_failed")
        db.add(run)
        db.flush()
        result = skill_engine.propose_skill_rules_with_llm(db, space)
        assert result["proposed_count"] == 1
        assert len(captured[0]["probe_facts"]) == 1
        assert "private-" not in json.dumps(captured)
        rule = db.scalar(
            select(RuleEffectiveness).where(
                RuleEffectiveness.space_id == space,
                RuleEffectiveness.rule_text == "inspect timing",
            )
        )
        assert rule.state in {"NEEDS_REVIEW", "ACTIVE"}
        assert rule.evidence_ids_json == [str(run.id)]
