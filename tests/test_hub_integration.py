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
        assert "AI 指挥台" not in page.text
        assert "提测与配额" in page.text
        assert "设置与审计" in page.text
        assert page.headers["cache-control"] == "no-store"
        assert "connect-src 'self'" in page.headers["content-security-policy"]
        assert client.get("/manage/assets/apex-v3.css").status_code == 200
        assert client.get("/manage/assets/v3/main.js").status_code == 200
        assert client.get("/manage/assets/platform.css").status_code == 404
        assert client.get("/manage/assets/platform.js").status_code == 404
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


def test_manual_review_leaves_active_assessment_lease_intact(hub):
    client, admin, [(_, _, auth), (_, _, other)] = hub
    response = client.post("/api/v1/proposals", headers=auth, json=proposal())
    assert response.status_code == 201
    pid = UUID(response.json()["proposal_id"])
    token = uuid4()
    with Session(admin) as db, db.begin():
        job = db.scalars(select(Job).filter_by(proposal_id=pid)).one()
        job.status = "running"
        job.lease_token = token
        job.lease_until = datetime.now(UTC) + timedelta(minutes=2)
    for action in ("approve", "reject"):
        url = f"/api/v1/maintainer/proposals/{pid}/{action}"
        assert (
            client.post(url, headers=other, json={"reason": "test"}).status_code == 404
        )
        blocked = client.post(url, headers=auth, json={"reason": "test"})
        assert (
            blocked.status_code == 409
            and blocked.json()["code"] == "REVIEW_IN_PROGRESS"
        )
    with Session(admin) as db, db.begin():
        job = db.scalars(select(Job).filter_by(proposal_id=pid)).one()
        assert job.status == "running" and job.lease_token == token
        job.status, job.lease_token, job.lease_until = "completed", None, None
    assert (
        client.post(
            f"/api/v1/maintainer/proposals/{pid}/reject",
            headers=auth,
            json={"reason": "test"},
        ).status_code
        == 200
    )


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
    worker = create_engine(os.environ["APEX_TEST_WORKER_DB_URL"])
    try:
        with worker.connect() as connection:
            for table, privilege in [
                ("evidence_verifications", "INSERT"),
                ("releases", "INSERT"),
                ("release_heads", "UPDATE"),
                ("spaces", "UPDATE"),
                ("team_invites", "SELECT"),
                ("publication_outbox", "INSERT"),
            ]:
                assert not connection.scalar(
                    text("SELECT has_table_privilege(current_user, :t, :p)"),
                    {"t": table, "p": privilege},
                )
        while process_one(worker):
            pass
    finally:
        worker.dispose()
    assert (
        client.get(f"/api/v1/proposals/{proposal_id}", headers=auth).json()["status"]
        == "reviewing"
    )
    assert client.get("/api/v1/releases/latest", headers=auth).status_code == 404
    approved = client.post(
        f"/api/v1/maintainer/proposals/{proposal_id}/approve",
        headers=auth,
        json={"reason": "Synthetic evidence reviewed"},
    )
    assert approved.status_code == 200, approved.text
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
