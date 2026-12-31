"""V3 ledger dry run against an isolated PostgreSQL instance, using synthetic materials."""

import io
import json
import os
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.admin import create_private_space
from app.auth import SCOPES, Principal
from app.errors import ApiError
from app.models import UserMembership
from app.platform import ledger
from app.platform.ledger_models import Operator
from app.platform.models import User

OP = "synthetic-05"


@pytest.fixture
def team():
    url = os.getenv("APEX_TEST_DB_URL")
    if not url:
        pytest.skip("Run tests/integration.sh with isolated PostgreSQL")
    engine = create_engine(url)
    with Session(engine) as db, db.begin():
        space, team_id = create_private_space(db, uuid4().hex, uuid4().hex)
        members = []
        for label in ("Alice", "Bob"):
            account = User(
                username=uuid4().hex, display_name=label, password_hash="synthetic"
            )
            db.add(account)
            db.flush()
            db.add(
                UserMembership(
                    user_id=account.id,
                    space_id=space,
                    team_id=team_id,
                    role="maintainer" if label == "Alice" else "contributor",
                )
            )
            members.append(
                Principal(
                    uuid4(),
                    space,
                    team_id,
                    SCOPES,
                    user_id=account.id,
                    display_name=label,
                )
            )
    yield engine, *members
    engine.dispose()


def _run(engine, actor, fn, *args, **kwargs):
    with Session(engine) as db, db.begin():
        db.execute(
            text(
                "SELECT set_config('apex.space_id',:space,true), set_config('apex.team_id',:team,true)"
            ),
            {"space": str(actor.space_id), "team": str(actor.team_id)},
        )
        return fn(db, actor, *args, **kwargs)


def _reserve(lock, content="synthetic", kind="first"):
    return dict(
        op_slug=OP,
        track="main",
        kind=kind,
        lock_id=lock["lock"]["id"],
        expected_parent_rev=lock["expected_parent_rev"],
        golden_sha256=lock["golden_sha256"],
        request_id=uuid4(),
        files={"src/kernel.cpp": content},
        git_parent="a" * 40,
        tests={"passed": True, "_approval": "internal-only"},
    )


def _report(entry, result="AC", score=40):
    return dict(
        id=UUID(entry["id"]),
        submission_id=f"synthetic-{entry['id']}",
        result=result,
        score=score,
        receipt={"result": result},
    )


def _promote(engine, actor):
    view = _run(engine, actor, ledger.overview, OP)
    return _run(
        engine,
        actor,
        ledger.promote,
        OP,
        view["lock"]["id"],
        view["expected_parent_rev"],
        view["golden_sha256"],
    )


def test_concurrent_lock_stale_parent_and_expiry(team):
    engine, alice, bob = team
    ready = Barrier(2)

    def claim(actor):
        ready.wait(timeout=5)
        try:
            return _run(engine, actor, ledger.claim, OP, 0, None)
        except ApiError as exc:
            assert exc.code == "WRITE_LOCK_HELD"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(claim, (alice, bob))
    assert bool(first) != bool(second)
    owner, other = (alice, bob) if first else (bob, alice)
    lock = first or second
    assert _run(engine, other, ledger.overview, OP)["lock"]["id"] is None
    for agent in (other, replace(owner, agent_id=uuid4())):
        with pytest.raises(ApiError) as error:
            _run(engine, agent, ledger.reserve, **_reserve(lock))
        assert error.value.code == "WRITE_LOCK_REQUIRED"
    with pytest.raises(ApiError) as error:
        _run(
            engine,
            owner,
            ledger.reserve,
            **{**_reserve(lock), "expected_parent_rev": 1},
        )
    assert error.value.code == "STALE_PARENT"
    with pytest.raises(ApiError):
        _run(engine, owner, ledger.release, OP, lock["lock"]["id"], "x\n" * 11)
    _run(engine, owner, ledger.heartbeat, OP, lock["lock"]["id"])
    with Session(engine) as db, db.begin():
        op = db.scalar(select(Operator).filter_by(space_id=owner.space_id, op_slug=OP))
        op.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    with pytest.raises(ApiError):
        _run(engine, owner, ledger.reserve, **_reserve(lock))
    new = _run(engine, other, ledger.claim, OP, 0, None)
    assert new["lock"]["id"] != lock["lock"]["id"]
    _run(engine, other, ledger.release, OP, new["lock"]["id"], "rev 0\nnext\nrisk")
    assert (
        _run(engine, owner, ledger.recent_audits, action="handoff")[0]["actor"]
        == other.display_name
    )


def test_three_pointers_quota_replay_and_evidence(team):
    engine, alice, bob = team
    lock = _run(engine, alice, ledger.claim, OP, 0, None)
    initial = _run(engine, alice, ledger.reserve, **_reserve(lock))
    with pytest.raises(ApiError):
        _run(engine, bob, ledger.report, **_report(initial))
    _run(engine, alice, ledger.report, **_report(initial, "PENDING", None))
    with pytest.raises(ApiError):
        _run(engine, alice, ledger.reserve, **_reserve(lock))
    final = _run(engine, alice, ledger.report, **_report(initial))
    assert _run(engine, alice, ledger.report, **_report(initial)) == final
    with pytest.raises(ApiError):
        _run(engine, alice, ledger.report, **_report(initial, score=41))
    first = _promote(engine, alice)
    assert first["golden"] == first["latest"] == final
    with pytest.raises(ApiError):
        _run(
            engine,
            alice,
            ledger.reserve,
            **{**_reserve(first), "golden_sha256": "f" * 64},
        )
    candidate = _run(
        engine, alice, ledger.reserve, **_reserve(first, "faster", "retest")
    )
    _run(engine, alice, ledger.report, **_report(candidate, score=48))
    second = _promote(engine, alice)
    assert second["previous_golden"] == first["golden"]
    bad = _run(engine, alice, ledger.reserve, **_reserve(second, "slower", "retry"))
    _run(engine, alice, ledger.report, **_report(bad, score=28))
    with pytest.raises(ApiError) as error:
        _promote(engine, alice)
    assert error.value.code == "GOLDEN_NOT_ELIGIBLE"
    degraded = _run(engine, alice, ledger.overview, OP)
    for kind in ("first", "restore"):
        with pytest.raises(ApiError):
            _run(engine, alice, ledger.reserve, **_reserve(first, "synthetic", kind))
    with pytest.raises(ApiError):
        _run(
            engine, alice, ledger.reserve, **_reserve(degraded, "mismatched", "restore")
        )
    files = _run(engine, alice, ledger.golden_files, OP)
    restore = _run(
        engine,
        alice,
        ledger.reserve,
        **{**_reserve(degraded, kind="restore"), "files": files},
    )
    _run(engine, alice, ledger.report, **_report(restore, score=48))
    restored = _run(engine, alice, ledger.overview, OP)
    assert (
        restored["latest"]["rev"] == 4
        and restored["latest"]["sha256"] == second["golden_sha256"]
    )
    assert restored["golden"] == second["golden"]
    assert restored["previous_golden"] == first["golden"]
    evidence = _run(
        engine, alice, ledger.export_evidence, restored["latest"]["submission_id"]
    )
    with zipfile.ZipFile(io.BytesIO(evidence)) as bundle:
        tests = json.loads(bundle.read("tests.json"))
        assert tests["golden_tests"] == {"passed": True}
        assert tests["restore_from"] == second["golden"]["submission_id"]
    quota = _run(engine, alice, ledger.quota)["main"]
    assert [quota[k] for k in ledger.KINDS] == [1, 1, 1, 1]
    assert quota["used"] == 4 and quota["pending"] == 0
    public = _run(engine, bob, ledger.submissions)
    assert len(public) == 4 and all(
        "files" not in version and "tests" not in version for version in public
    )
    with pytest.raises(ApiError):
        _run(engine, bob, ledger.source, initial["id"])
    _run(engine, alice, ledger.grant, OP, bob.user_id, True)
    _run(engine, bob, ledger.source, final["submission_id"])
    start = time.monotonic()
    data = _run(engine, bob, ledger.export_evidence, final["submission_id"])
    assert time.monotonic() - start < 30
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        assert bundle.read("source/src/kernel.cpp") == b"synthetic"
        manifest = json.loads(bundle.read("manifest.json"))
        assert manifest["sha256"] == final["sha256"]
        assert manifest["parent_rev"] == 0 and manifest["git_parent"] == "a" * 40
        assert manifest["finalized_at"] and manifest["created_at"]
        assert json.loads(bundle.read("receipt.json")) == {"result": "AC"}
        assert json.loads(bundle.read("tests.json")) == {"passed": True}
        assert {"source_read", "source_exported"} <= {
            a["action"] for a in json.loads(bundle.read("audit.json"))
        }
    _run(engine, alice, ledger.grant, OP, bob.user_id, False)
    with pytest.raises(ApiError):
        _run(engine, bob, ledger.export_evidence, final["submission_id"])


def test_web_delegation_quota_protection_and_parallel_probe(team):
    engine, alice, bob = team
    web = replace(alice, agent_id=alice.user_id, auth_method="session")
    lock = _run(engine, web, ledger.claim, OP, 0, None)
    assert _run(engine, alice, ledger.overview, OP)["lock"]["id"] is None
    with pytest.raises(ApiError):
        _run(engine, alice, ledger.release, OP, lock["lock"]["id"], "先交接")
    main = _run(engine, alice, ledger.reserve, **_reserve(lock))
    probe = _run(
        engine,
        bob,
        ledger.reserve,
        **{**_reserve(lock, "independent-shell"), "track": "probe", "lock_id": None},
    )
    _run(engine, bob, ledger.report, **_report(probe))
    _run(engine, alice, ledger.report, **_report(main))
    next_lock = _promote(engine, web)
    assert next_lock["golden"]["id"] == main["id"]
    with pytest.raises(ApiError):
        _run(
            engine,
            replace(alice, agent_id=uuid4()),
            ledger.reserve,
            **_reserve(next_lock),
        )
    _run(
        engine,
        web,
        ledger.update_policy,
        lock_minutes=30,
        daily_main=2,
        daily_probe=1,
        recovery_reserve=1,
        cutoff_locked=False,
    )
    with pytest.raises(ApiError) as error:
        _run(engine, alice, ledger.reserve, **_reserve(next_lock, "something", "retry"))
    assert error.value.code == "QUOTA_EXHAUSTED"
    refused = _run(engine, alice, ledger.reserve, **_reserve(next_lock, kind="restore"))
    _run(engine, alice, ledger.report, **_report(refused, "SUBMIT_ERROR", None))
    quota = _run(engine, alice, ledger.quota)
    assert quota["main"]["remaining"] == 1 and quota["probe"]["remaining"] == 0
    _run(
        engine,
        web,
        ledger.update_policy,
        lock_minutes=30,
        daily_main=20,
        daily_probe=1,
        recovery_reserve=0,
        cutoff_locked=True,
    )
    with pytest.raises(ApiError) as error:
        _run(engine, alice, ledger.reserve, **_reserve(next_lock))
    assert error.value.code == "CUTOFF_LOCKED"


def test_concurrent_agents_can_only_reserve_one_main_submission(team):
    engine, alice, _ = team
    web = replace(alice, agent_id=alice.user_id, auth_method="session")
    lock = _run(engine, web, ledger.claim, OP, 0, None)
    contenders = (alice, replace(alice, agent_id=uuid4()))
    ready = Barrier(2)

    def submit(actor):
        ready.wait(timeout=5)
        try:
            return _run(engine, actor, ledger.reserve, **_reserve(lock))
        except ApiError as exc:
            assert exc.code == "WRITE_LOCK_REQUIRED"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(submit, contenders)
    assert bool(first) != bool(second)
    assert _run(engine, web, ledger.quota)["main"]["used"] == 1
    accepted = first or second
    holder = contenders[0] if first else contenders[1]
    _run(engine, holder, ledger.report, **_report(accepted, "PENDING", None))
    with pytest.raises(ApiError) as conflict:
        _run(
            engine,
            holder,
            ledger.report,
            **{**_report(accepted, "SUBMIT_ERROR", None), "submission_id": None},
        )
    assert conflict.value.code == "RECEIPT_CONFLICT"
    assert _run(engine, web, ledger.quota)["main"]["used"] == 1


@pytest.mark.parametrize(
    "path", ("../x", "/x", "x/../y", "x\\y", "d:/foo", ".", "x//z")
)
def test_invalid_archive_path(path):
    with pytest.raises(ApiError):
        ledger._validate_files({path: "synthetic"})


def test_concurrent_reservations_share_one_quota_slot(team):
    engine, alice, bob = team
    _run(
        engine,
        alice,
        ledger.update_policy,
        lock_minutes=30,
        daily_main=2,
        daily_probe=1,
        recovery_reserve=1,
        cutoff_locked=False,
    )
    ready = Barrier(2)

    def reserve(actor):
        slug = f"{OP}-{actor.display_name}"
        lock = _run(engine, actor, ledger.claim, slug, 0, None)
        ready.wait(timeout=5)
        try:
            return _run(
                engine, actor, ledger.reserve, **{**_reserve(lock), "op_slug": slug}
            )
        except ApiError as exc:
            assert exc.code == "QUOTA_EXHAUSTED"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(reserve, (alice, bob))
    assert bool(first) != bool(second)
    assert _run(engine, alice, ledger.quota)["main"]["pending"] == 1


def test_rest_source_grants_rls_and_denial_audit(team, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from material_fixtures import enroll

    from app.admin import issue_token
    from app.main import app
    from app.models import AgentCredential

    api_url = os.getenv("APEX_TEST_API_DB_URL")
    if not api_url:
        pytest.skip("Requires isolated API role")
    engine, alice, bob = team
    monkeypatch.setenv("APEX_DATABASE_URL", api_url)
    monkeypatch.setenv("APEX_MATERIAL_POLICY_FILE", str(tmp_path / "test_policy.json"))
    with Session(engine) as db, db.begin():
        headers = []
        for actor in (alice, bob):
            credential, token = issue_token(
                db, actor.space_id, actor.team_id, list(SCOPES)
            )
            db.get(AgentCredential, credential).owner_user_id = actor.user_id
            headers.append({"Authorization": f"Bearer {token}"})
            enroll(actor.space_id, credential)
        space, other = create_private_space(db, uuid4().hex, uuid4().hex)
        credential, token = issue_token(db, space, other, list(SCOPES))
        enroll(space, credential)
        unrelated = {"Authorization": f"Bearer {token}"}
    owner, peer = headers
    base = "/api/v1/ledger"
    with TestClient(app) as client:
        path = f"{base}/ops/{OP}"
        claimed = client.post(
            path + "/claim",
            headers=owner,
            json={"expected_parent_rev": 0, "golden_sha256": None},
        )
        assert claimed.status_code == 200
        assert client.get(path, headers=peer).json()["lock"]["id"] is None
        assert client.get(path, headers=unrelated).json()["lock"] is None
        with Session(engine) as db:
            holder = db.scalar(
                select(Operator.holder_id).filter_by(
                    space_id=alice.space_id, op_slug=OP
                )
            )
        actor = replace(alice, agent_id=holder)
        api = create_engine(api_url)
        try:
            entry = _run(api, actor, ledger.reserve, **_reserve(claimed.json()))
            settled = _run(api, actor, ledger.report, **_report(entry))
        finally:
            api.dispose()
        key = settled["submission_id"]
        item = f"{base}/submissions/{key}"
        assert client.get(item + "/source", headers=owner).status_code == 200
        assert client.get(item + "/source", headers=peer).status_code == 403
        assert client.get(item + "/source", headers=unrelated).status_code == 404
        assert client.get(item + "/evidence", headers=peer).status_code == 403
        for allowed in (True, False):
            res = client.put(
                path + "/grant",
                headers=owner,
                json={"user_id": str(bob.user_id), "allowed": allowed},
            )
            assert res.status_code == 200
            response = client.get(item + "/evidence", headers=peer)
            assert response.status_code == (200 if allowed else 403)
            if allowed:
                assert zipfile.is_zipfile(io.BytesIO(response.content))
        events = client.get(
            f"{base}/audits", headers=owner, params={"submission_id": key}
        ).json()["items"]
        assert sum(row["action"] == "source_denied" for row in events) == 3
        assert sum(row["action"] == "source_exported" for row in events) == 1

        # An existing personal token loses its write scopes with the live membership.
        from app.auth import credential_guard, token_digest

        digest = token_digest(owner["Authorization"].removeprefix("Bearer "))
        check = credential_guard(
            client.app.state.database_engine,
            replace(actor, display_name=None),
            digest,
            lambda: True,
        )
        assert check()
        with Session(engine) as db, db.begin():
            db.get(
                UserMembership, (alice.user_id, alice.space_id, alice.team_id)
            ).role = "reader"
        assert not check()
        assert client.get(path, headers=owner).status_code == 200
        assert (
            client.put(
                path + "/grant",
                headers=owner,
                json={"user_id": str(bob.user_id), "allowed": True},
            ).status_code
            == 403
        )
        assert (
            client.put(
                "/api/v1/dashboard/announcement", headers=owner, json={"text": "denied"}
            ).status_code
            == 403
        )
        rpc = client.post(
            "/api/mcp",
            headers={**owner, "Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "wf_reserve_probe",
                    "arguments": {"op_slug": OP, "hypothesis": "denied"},
                },
            },
        )
        assert rpc.json()["result"]["isError"]
        assert not client.get("/api/v1/facts/probes", headers=owner).json()["items"]
        with Session(engine) as db, db.begin():
            db.get(User, alice.user_id).disabled_at = datetime.now(UTC)
        assert client.get(path, headers=owner).status_code == 401


def _record(engine, actor, view, code, score, kind="retest", result="AC"):
    reserved = _run(engine, actor, ledger.reserve, **_reserve(view, code, kind))
    return _run(engine, actor, ledger.report, **_report(reserved, result, score))


def test_batch_and_problem_version_isolate_lineages_not_quota(team):
    engine, alice, bob = team
    second = replace(alice, batch_id="b2")
    updated = replace(second, problem_versions={OP: 2})
    reviewer = replace(bob, batch_id="b2", problem_versions={OP: 2})
    first_view = _run(engine, alice, ledger.claim, OP, 0, None)
    first_record = _record(engine, alice, first_view, "from batch 1", 90, "first")
    first = _promote(engine, alice)
    _run(engine, alice, ledger.grant, OP, bob.user_id, True)
    assert _run(engine, second, ledger.list_ops) == []
    assert _run(engine, second, ledger.list_grants) == []
    assert _run(engine, second, ledger.recent_audits) == []
    assert _run(engine, second, ledger.submissions) == []
    with pytest.raises(ApiError, match="未找到"):
        _run(engine, second, ledger.source, first_record["submission_id"])
    with pytest.raises(ApiError) as exc:
        _run(engine, second, ledger.report, **_report(first_record, score=90))
    assert exc.value.code == "RESERVATION_NOT_FOUND"
    with pytest.raises(ApiError):
        _run(engine, second, ledger.golden_files, OP)
    next_view = _run(engine, second, ledger.claim, OP, 0, None)
    other_record = _record(engine, second, next_view, "different problem", 45, "first")
    assert other_record["rev"] == first_record["rev"] == 1
    assert other_record["batch_id"] == "b2"
    assert _promote(engine, second)["golden"] == other_record
    assert _run(engine, alice, ledger.overview, OP)["golden"] == first_record
    assert not _run(engine, reviewer, ledger.can_read, other_record["submission_id"])
    assert _run(engine, updated, ledger.list_ops) == []
    assert _run(engine, updated, ledger.submissions, op_slug=OP) == []
    assert _run(engine, updated, ledger.recent_audits, op_slug=OP) == []
    new_lock = _run(engine, updated, ledger.claim, OP, 0, None)
    assert (
        len({first["lock"]["id"], next_view["lock"]["id"], new_lock["lock"]["id"]}) == 3
    )
    with pytest.raises(ApiError) as exc:
        _run(engine, updated, ledger.heartbeat, OP, next_view["lock"]["id"])
    assert exc.value.code == "WRITE_LOCK_REQUIRED"
    new_record = _record(engine, updated, new_lock, "new template", 60, "first")
    assert new_record["rev"] == 1 and new_record["problem_version_id"] == 2
    accepted = _promote(engine, updated)
    assert accepted["previous_golden"] is None
    old_view = _run(engine, updated, ledger.overview, OP, 1)
    assert old_view["historical_version"] and old_view["lock"] is None
    assert old_view["golden"] == other_record and not old_view["can_promote"]
    assert old_view["comparable_golden_score"] is None
    assert _run(
        engine, updated, ledger.submissions, op_slug=OP, problem_version_id=1
    ) == [other_record]
    # Replay the old version without touching the current lineage.
    assert (
        _run(engine, updated, ledger.report, **_report(other_record, score=45))
        == other_record
    )
    assert _run(engine, updated, ledger.list_ops) == [accepted]
    _run(engine, updated, ledger.grant, OP, bob.user_id, True, 1)
    assert _run(engine, updated, ledger.list_grants) == []
    assert _run(engine, reviewer, ledger.can_read, other_record["submission_id"])
    assert not _run(engine, reviewer, ledger.can_read, new_record["submission_id"])
    _run(engine, updated, ledger.grant, OP, bob.user_id, False, 1)
    assert not _run(engine, reviewer, ledger.can_read, other_record["submission_id"])
    _run(engine, updated, ledger.grant, OP, bob.user_id, True, 2)
    assert not _run(engine, reviewer, ledger.can_read, other_record["submission_id"])
    assert _run(engine, reviewer, ledger.can_read, new_record["submission_id"])
    last = _record(engine, updated, accepted, "next template", 61)
    data = _run(engine, reviewer, ledger.export_evidence, last["submission_id"])
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
        assert manifest["parent"] == new_record
        assert (
            manifest["batch_id"],
            manifest["problem_version_id"],
            manifest["evaluation_round_id"],
        ) == ("b2", 2, 1)
        assert all(
            (e["batch_id"], e["problem_version_id"]) == ("b2", 2)
            for e in json.loads(bundle.read("audit.json"))
        )
    assert _run(engine, bob, ledger.can_read, first_record["submission_id"])
    assert _run(engine, alice, ledger.quota) == _run(engine, updated, ledger.quota)
    assert _run(engine, alice, ledger.quota)["main"]["used"] == 4


def test_only_current_round_score_can_promote_or_recalibrate(team):
    engine, alice, _ = team
    old = replace(alice, batch_id="b2")
    new = replace(old, evaluation_round_id=2)
    start = _run(engine, old, ledger.claim, OP, 0, None)
    first = _record(engine, old, start, "first", 80, "first")
    accepted = _promote(engine, old)
    original = _record(engine, old, accepted, "stable", 95)
    _promote(engine, old)
    late = _record(engine, old, _run(engine, old, ledger.overview, OP), "different", 99)
    current = _run(engine, new, ledger.overview, OP)
    assert current["golden"] == original and current["latest"] == late
    assert current["needs_recalibration"] and not current["can_promote"]
    assert (
        current["comparable_golden_score"] is current["comparable_latest_score"] is None
    )
    with pytest.raises(ApiError) as exc:
        _promote(engine, new)
    assert exc.value.code == "RECALIBRATION_REQUIRED"
    # A higher score on different source or a failed retest cannot establish a baseline.
    for code, kind, result, score in (
        ("other", "retest", "AC", 100),
        ("stable", "first", "AC", 100),
        ("stable", "retest", "WA", None),
        ("stable", "retest", "UNSCORED", None),
    ):
        _record(engine, new, current, code, score, kind, result)
        current = _run(engine, new, ledger.overview, OP)
        assert current["needs_recalibration"] and not current["can_promote"]
        with pytest.raises(ApiError) as exc:
            _promote(engine, new)
        assert exc.value.code == "RECALIBRATION_REQUIRED"
    retest = _record(engine, new, current, "stable", 86)
    assert _run(engine, new, ledger.overview, OP)["can_promote"]
    calibrated = _promote(engine, new)
    assert not calibrated["needs_recalibration"]
    assert calibrated["golden"] == retest
    assert calibrated["comparable_golden_score"] == 86
    assert calibrated["previous_golden"] == first
    assert _run(engine, new, ledger.submissions, evaluation_round_id=1) == [
        late,
        original,
        first,
    ]
    events = _run(
        engine,
        new,
        ledger.recent_audits,
        action="golden_recalibrated",
        evaluation_round_id=2,
    )
    assert len(events) == 1 and events[0]["submission_id"] == retest["submission_id"]
    for code in ("stable", "other"):
        _record(engine, new, calibrated, code, 55)
        calibrated = _run(engine, new, ledger.overview, OP)
        assert not calibrated["can_promote"]
        with pytest.raises(ApiError) as exc:
            _promote(engine, new)
        assert exc.value.code == "GOLDEN_NOT_ELIGIBLE"
    faster = _record(engine, new, calibrated, "new fast", 88)
    promoted = _promote(engine, new)
    assert promoted["golden"] == faster and promoted["previous_golden"] == retest
    final = replace(new, evaluation_round_id=3)
    restored = _record(
        engine,
        final,
        _run(engine, final, ledger.overview, OP),
        "new fast",
        80,
        "restore",
    )
    assert _promote(engine, final)["golden"] == restored
    assert _run(engine, final, ledger.overview, OP)["previous_golden"] == retest


def test_batch_headers_and_real_role_preserve_history(platform_hub):
    from app.auth import resolve_agent, token_digest

    client, _, (a, _) = platform_hub
    api = client.app.state.database_engine
    with Session(api) as db:
        actor = replace(resolve_agent(db, token_digest(a[3])), batch_id="b2")
    base = "/api/v1/ledger"
    op = f"{base}/ops/{OP}"
    settings = "/api/v1/batches"
    headers = {**a[2], "X-Apex-Batch": "b2", "X-Apex-Revision": "1"}
    created = client.post(
        settings,
        headers=a[2],
        json={
            "batch_id": "b2",
            "name": "第二批",
            "mode": "public",
            "public_points": 10,
            "total_points": 50,
        },
    )
    assert created.status_code == 201, created.text
    lock = client.post(
        op + "/claim",
        headers=headers,
        json={"expected_parent_rev": 0, "golden_sha256": None},
    ).json()
    entry = _run(api, actor, ledger.reserve, **_reserve(lock))
    stage = settings + "/b2/rounds"
    advance = {"label": "新增公开点", "public_points": 20}
    assert (
        client.post(stage, headers=headers, json=advance).json()["code"]
        == "SUBMISSION_PENDING"
    )
    final = _run(api, actor, ledger.report, **_report(entry, score=88))
    promote = {
        "expected_parent_rev": 1,
        "golden_sha256": None,
        "lock_id": lock["lock"]["id"],
    }
    assert (
        client.post(op + "/promote", headers=headers, json=promote).status_code == 200
    )
    assert client.post(stage, headers=headers, json=advance).status_code == 201
    assert client.get(op, headers=headers).status_code == 409
    headers["X-Apex-Revision"] = "2"
    state = client.get(op, headers=headers).json()
    assert state["needs_recalibration"] and state["golden"] == final
    path = f"{base}/submissions/{final['submission_id']}/evidence"
    assert client.get(path, headers=a[2]).status_code == 404
    assert client.get(op, headers=a[2]).json()["golden"] is None
    assert client.get(base + "/quota", headers=a[2]).json()["main"]["used"] == 1
    versions = settings + f"/b2/ops/{OP}/versions"
    reason = {"reason": "模板变化"}
    assert (
        client.post(versions, headers=headers, json=reason).json()["code"]
        == "WRITE_LOCK_HELD"
    )
    assert client.post(
        op + "/release",
        headers=headers,
        json={"lock_id": lock["lock"]["id"], "handoff": "v1"},
    ).is_success
    assert client.post(versions, headers=headers, json=reason).status_code == 201
    headers["X-Apex-Revision"] = "3"
    assert client.get(op, headers=headers).json()["latest"] is None
    history = client.get(op + "?problem_version_id=1", headers=headers).json()
    assert history["historical_version"] and history["golden"] == final
    assert (
        client.get(
            base + "/submissions", headers=headers, params={"op_slug": OP}
        ).json()["items"]
        == []
    )
    filters = {"op_slug": OP, "problem_version_id": 1, "evaluation_round_id": 1}
    assert client.get(base + "/submissions", headers=headers, params=filters).json()[
        "items"
    ] == [final]
    all_versions = {"op_slug": OP, "all_versions": True}
    assert client.get(
        base + "/submissions", headers=headers, params=all_versions
    ).json()["items"] == [final]
    assert zipfile.is_zipfile(io.BytesIO(client.get(path, headers=headers).content))
    events = client.get(
        base + "/audits",
        headers=headers,
        params={**filters, "action": "source_exported"},
    ).json()["items"]
    assert len(events) == 1 and events[0]["submission_id"] == final["submission_id"]
    assert (
        client.get(
            base + "/audits",
            headers=headers,
            params={**all_versions, "action": "source_exported"},
        ).json()["items"]
        == events
    )
