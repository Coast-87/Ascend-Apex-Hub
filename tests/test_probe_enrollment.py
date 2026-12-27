"""Synthetic local enrollment against the actual API with isolated, non-owner PostgreSQL."""

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_judge_channels import local_enroll, pickup, queue, register
from test_material_policy import env as env
from test_material_policy import scenario as scenario

from app.models import AgentCredential
from app.platform import probe_sessions
from app.platform.models import (
    JudgeSubmission,
    JudgeSubmitter,
    ProbeAttempt,
    ProbeEvent,
)

CHANNELS = "/api/v1/judge/channels"
EXCHANGE = "/api/v1/judge/probe-session"
REGISTER = "/api/v1/judge/submitters/register"


def issue(s, p, **changes):
    res = s.c.post(EXCHANGE, headers=s.h(1), json={**p.node, **changes})
    assert res.status_code == 200, res.text
    assert "no-store" in res.headers["cache-control"]
    assert 0 < res.json()["expires_in"] <= 600
    return {"Authorization": "Bearer " + res.json()["token"]}


def tools(s, h):
    return s.c.post(
        "/api/mcp",
        headers={**h, "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )


def test_single_key_and_restricted_session(scenario, monkeypatch, caplog):
    s = scenario
    p = local_enroll(s, monkeypatch)
    parent = p.headers
    res = tools(s, parent)
    assert res.status_code == 200 and "wf_get_op_overview" in res.text
    status = s.c.get(CHANNELS, headers=parent).json()
    assert status["probe_enrollment"] == "READY" and "binding" not in status
    assert (
        s.c.post(
            REGISTER, headers=parent, json={"label": p.node["label"], "kind": "probe"}
        ).status_code
        == 403
    )
    for h in (s.h(), s.h(2)):
        assert s.c.post(EXCHANGE, headers=h, json=p.node).status_code == 403
    for changes in (
        {"kind": "main"},
        {"label": "stranger"},
        {"account_fingerprint": "b" * 16},
        {"cookies": "synthetic-private-cookie-canary"},
    ):
        resp = s.c.post(EXCHANGE, headers=parent, json={**p.node, **changes})
        assert resp.status_code in (403, 422)
        assert "synthetic-private-cookie-canary" not in resp.text
    p.headers = issue(s, p)
    assert s.c.get(CHANNELS, headers=p.headers).json() == {
        "probe": True,
        "main": False,
        "binding": p.node,
    }
    assert tools(s, p.headers).status_code in (401, 403)
    assert s.c.get(s.url, headers=p.headers).status_code == 403
    assert s.c.post(EXCHANGE, headers=p.headers, json=p.node).status_code == 403
    assert (
        s.c.post("/api/v1/workflow/claim", headers=p.headers, json={}).status_code
        == 403
    )
    for kind, label in (("main", p.node["label"]), ("probe", "other")):
        assert (
            s.c.post(
                REGISTER, headers=p.headers, json={"label": label, "kind": kind}
            ).status_code
            == 403
        )
    queue(s, p)
    register(s, p)
    heartbeat = p.poll.removesuffix("/poll") + "/heartbeat"
    r = s.c.post(
        heartbeat, headers=p.headers, json={"daily_limit": 999, "daily_used": 10}
    )
    assert r.json()["daily_used"] == 0 and r.json()["daily_limit"] == 50
    with Session(s.engine) as db:
        assert not db.get(ProbeAttempt, p.row)
    job = pickup(s, p)
    assert s.c.get(job["download_path"], headers=p.headers).status_code == 200
    assert (
        s.c.get(p.route + "/material/" + str(s.snaps[0]), headers=p.headers).status_code
        == 403
    )
    assert s.c.post(p.route + "/confirm", headers=parent).status_code == 403
    assert s.c.post(p.route + "/confirm", headers=p.headers).json()["confirmed"]
    p.headers = issue(s, p)
    assert s.c.post(p.route + "/confirm", headers=p.headers).status_code == 409
    assert (
        s.c.post(
            p.route + "/report",
            headers=p.headers,
            json={"status": "Pending", "submission_id": "demo"},
        ).status_code
        == 200
    )
    s.rules["judge_channels"]["probe"] = False
    s.save()
    assert s.c.post(EXCHANGE, headers=parent, json=p.node).status_code == 403
    assert (
        s.c.post(p.poll, headers=p.headers, json={"protocol": "judge-v1"}).status_code
        == 403
    )
    receipt = issue(s, p, receipt_only=True)
    assert (
        s.c.post(p.poll, headers=receipt, json={"protocol": "judge-v1"}).status_code
        == 403
    )
    report = {"status": "Pass", "submission_id": "demo", "score": 66, "daily_used": 0}
    assert (
        s.c.post(p.route + "/report", headers=receipt, json=report).status_code == 200
    )
    assert s.c.post(p.route + "/report", headers=receipt, json=report).json()[
        "replayed"
    ]
    s.rules["judge_channels"]["probe"] = True
    s.save()
    register(s, p)
    with Session(s.engine) as db:
        assert db.get(ProbeAttempt, p.row).state == "consumed"
        sender = db.get(JudgeSubmitter, db.get(JudgeSubmission, p.row).submitter_id)
        assert sender.daily_used == 1 and sender.status == "cooldown"
        events = list(
            db.scalars(select(ProbeEvent).where(ProbeEvent.space_id == s.space))
        )
        assert len([e for e in events if e.kind == "judge_send"]) == 1
        audit = caplog.text + json.dumps([e.payload for e in events], default=str)
        assert all(
            part not in audit
            for part in (
                "ajp_",
                "apx_",
                p.node["account_fingerprint"],
                "synthetic-private-cookie-canary",
            )
        )
    assert "wf_get_op_overview" in tools(s, parent).text


@pytest.mark.parametrize(
    "change",
    ["revoke", "expiry", "binding", "remove", "rotate", "disabled", "withdraw_scope"],
)
def test_no_pickup_after_revocation(scenario, monkeypatch, change):
    from cryptography.fernet import Fernet
    from sqlalchemy import func

    s = scenario
    p = local_enroll(s, monkeypatch)
    p.headers = issue(s, p)
    queue(s, p)
    register(s, p)
    g = s.rules["subjects"][p.member]
    if change == "revoke" or change == "withdraw_scope":
        with Session(s.engine) as db, db.begin():
            cred = db.get(AgentCredential, UUID(p.member))
            if change == "revoke":
                cred.revoked_at = func.now()
            else:
                cred.scopes = ["knowledge:read"]
    elif change == "expiry":
        g["probe_enrollment"]["expires_at"] = "2001-01-01T00:00:00Z"
    elif change == "binding":
        g["probe_enrollment"]["account_fingerprint"] = "d" * 16
    elif change == "remove":
        del g["probe_enrollment"]
    elif change == "rotate":
        monkeypatch.setenv("APEX_JUDGE_SESSION_KEY", Fernet.generate_key().decode())
    else:
        s.rules["judge_channels"]["probe"] = False
    s.save()
    assert s.c.post(
        p.poll, headers=p.headers, json={"protocol": "judge-v1"}
    ).status_code in (401, 403)
    with Session(s.engine) as db:
        assert db.get(JudgeSubmission, p.row).queue_status == "queued"
        assert db.get(ProbeAttempt, p.row) is None
    if change not in {"revoke", "withdraw_scope"}:
        assert "wf_get_op_overview" in tools(s, s.h(1)).text


def test_session_disabled_expiry_and_rebinding(scenario, monkeypatch):
    s = scenario
    p = local_enroll(s, monkeypatch)
    key = probe_sessions._cipher()
    monkeypatch.delenv("APEX_JUDGE_SESSION_KEY")
    assert (
        s.c.get(CHANNELS, headers=s.h(1)).json()["probe_enrollment"]
        == "PROBE_SESSION_DISABLED"
    )
    assert s.c.post(EXCHANGE, headers=s.h(1), json=p.node).status_code == 403
    monkeypatch.setenv("APEX_JUDGE_SESSION_KEY", "malformed-key")
    assert s.c.post(EXCHANGE, headers=s.h(1), json=p.node).status_code == 403
    monkeypatch.setattr(probe_sessions, "_cipher", lambda: key)
    with monkeypatch.context() as m:
        m.setattr(probe_sessions, "TTL", 0)
        assert s.c.post(EXCHANGE, headers=s.h(1), json=p.node).status_code == 403
    p.headers = issue(s, p)
    queue(s, p)
    register(s, p)
    pickup(s, p)
    assert s.c.post(p.route + "/confirm", headers=p.headers).json()["confirmed"]
    s.rules["subjects"][p.member]["probe_enrollment"]["approval_id"] = str(uuid4())
    s.save()
    another = issue(s, p)
    for h in (p.headers, another):
        assert (
            s.c.post(
                p.route + "/report",
                headers=h,
                json={"submission_id": "fake", "status": "Pass"},
            ).status_code
            == 403
        )
    with Session(s.engine) as db:
        assert db.get(ProbeAttempt, p.row).state == "uncertain"


@pytest.mark.parametrize("bad", ["role", "kind", "account", "label"])
def test_no_probe_main_identity_overlap(scenario, monkeypatch, bad):
    s = scenario
    p = local_enroll(s, monkeypatch)
    g = s.rules["subjects"][p.member]
    if bad == "role":
        g["role"] = "information"
    elif bad == "kind":
        g["probe_enrollment"]["kind"] = "main"
    else:
        s.rules["subjects"][s.admin].update(
            role="submitter",
            submitter={
                "kind": "main",
                "label": p.node["label"] if bad == "label" else "other",
                "account_fingerprint": p.node["account_fingerprint"]
                if bad == "account"
                else "e" * 16,
            },
        )
    s.save()
    assert s.c.post(EXCHANGE, headers=s.h(1), json=p.node).status_code == 403


@pytest.mark.parametrize("stage", ["pickup", "confirm"])
@pytest.mark.parametrize("change", ["expiry", "revocation"])
def test_session_rechecked_after_space_lock(scenario, monkeypatch, stage, change):
    from datetime import datetime, timedelta

    from sqlalchemy import func
    from test_judge_channels import _no_authorization

    from app.platform import judge_channels, material_policy, probe_budget

    s = scenario
    p = local_enroll(s, monkeypatch)
    p.headers = issue(s, p)
    queue(s, p)
    register(s, p)
    if stage == "confirm":
        pickup(s, p)
    module = judge_channels if stage == "confirm" else probe_budget
    original = module.lock_space

    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=11)

    def wait(db, space):
        original(db, space)
        if change == "expiry":
            monkeypatch.setattr(material_policy, "datetime", ExpiredClock)
        else:
            with Session(s.engine) as other, other.begin():
                other.get(AgentCredential, UUID(p.member)).revoked_at = func.now()

    monkeypatch.setattr(module, "lock_space", wait)
    if stage == "confirm":
        result = s.c.post(p.route + "/confirm", headers=p.headers)
        _no_authorization(s, p)
    else:
        result = s.c.post(p.poll, headers=p.headers, json={"protocol": "judge-v1"})
        with Session(s.engine) as db:
            assert db.get(JudgeSubmission, p.row).queue_status == "queued"
            assert db.get(ProbeAttempt, p.row) is None
    assert (
        result.status_code == 403
        and result.json()["code"] == "PROBE_ENROLLMENT_REVOKED"
    )


def test_extension_allows_reconciliation_but_does_not_extend_old_ticket(
    scenario, monkeypatch
):
    from types import SimpleNamespace

    s = scenario
    p = local_enroll(s, monkeypatch)
    p.headers = issue(s, p)
    queue(s, p)
    register(s, p)
    pickup(s, p)
    assert s.c.post(p.route + "/confirm", headers=p.headers).json()["confirmed"]
    old = probe_sessions.decode(p.headers["Authorization"].split()[1])
    s.rules["subjects"][p.member]["probe_enrollment"]["expires_at"] = (
        "2100-01-01T00:00:00Z"
    )
    s.save()
    with monkeypatch.context() as m:
        m.setattr(probe_sessions, "time", SimpleNamespace(time=lambda: old.expires + 1))
        assert s.c.get(CHANNELS, headers=p.headers).status_code == 401
    receipt = issue(s, p, receipt_only=True)
    assert (
        s.c.post(
            p.route + "/report",
            headers=receipt,
            json={"submission_id": "pending-1", "status": "Pass"},
        ).status_code
        == 200
    )


def test_same_label_and_account_in_other_space_cannot_take_over(scenario, monkeypatch):
    s = scenario
    p = local_enroll(s, monkeypatch)
    p.headers = issue(s, p)
    queue(s, p)
    register(s, p)
    job = pickup(s, p)
    foreign = next(v for k, v in s.data.items() if k != str(s.space))
    foreign["judge_channels"] = {"probe": True}
    next(iter(foreign["subjects"].values())).update(s.rules["subjects"][p.member])
    s.save()
    res = s.c.post(EXCHANGE, headers=s.h(2), json=p.node)
    assert res.status_code == 200
    h = {"Authorization": "Bearer " + res.json()["token"]}
    assert s.c.get(CHANNELS, headers=h).json()["binding"] == p.node
    assert s.c.post(p.poll, headers=h, json={"protocol": "judge-v1"}).status_code == 404
    assert s.c.get(job["download_path"], headers=h).status_code == 403
    assert s.c.post(p.route + "/confirm", headers=h).status_code == 403
    assert (
        s.c.post(
            p.route + "/report",
            headers=h,
            json={"submission_id": "foreign", "status": "Pass"},
        ).status_code
        == 404
    )
    assert s.c.post(p.route + "/confirm", headers=p.headers).json()["confirmed"]


def test_edge_ticket_renewal_and_account_change(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace

    from clients import apex_edge as edge

    path = tmp_path / "fake.json"
    path.write_text(
        json.dumps({"uid": "local", "cookies": [{"name": "demo", "value": "test"}]})
    )
    monkeypatch.setenv("APEX_EDGE_JUDGE_KIND", "probe")
    clock = [1.0]
    monkeypatch.setattr(edge, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    calls = []

    def exchange(self, method, route, body):
        assert self._token == "apx_test" and route == EXCHANGE and method == "POST"
        calls.append(body["receipt_only"])
        return {
            "token": "ajp_fake" + str(len(calls)),
            "expires_in": 600,
            "receipt_only": calls[-1],
        }

    monkeypatch.setattr(edge.EdgeHubClient, "request_json", exchange)
    client = edge.EdgeHubClient("https://hub.invalid", "apx_test")
    local = edge._LocalProbeSession(
        client, path, "", hashlib.sha256(b"local").hexdigest()[:16]
    )
    assert local.bearer(CHANNELS) == local.bearer(REGISTER) == "ajp_fake1"
    clock[0] += 571
    assert local.bearer(REGISTER) == "ajp_fake2"
    with pytest.raises(edge.EdgeError, match="PROBE_SESSION_SCOPE"):
        local.bearer("/api/mcp")
    path.write_text(
        json.dumps({"uid": "other", "cookies": [{"name": "demo", "value": "test"}]})
    )
    with pytest.raises(edge.EdgeError, match="SUBMITTER_ACCOUNT_MISMATCH"):
        local.bearer(REGISTER)
    clock[0] += 700
    assert local.bearer("/api/v1/judge/submissions/fake/report") == "ajp_fake3"
    assert calls == [False, False, True]


def test_check_only_requires_local_cookie_for_builtin_submitter(tmp_path, monkeypatch):
    import hashlib

    from clients import apex_edge as edge

    path = tmp_path / "fake.json"
    path.write_text(json.dumps({"uid": "local"}))
    monkeypatch.setenv("APEX_EDGE_JUDGE_KIND", "probe")
    monkeypatch.setenv("APEX_JUDGE_TOKEN", "apx_dedicated")
    monkeypatch.setattr(
        edge.EdgeHubClient,
        "request_json",
        lambda *a: {
            "probe": True,
            "binding": {
                "kind": "probe",
                "label": "dedicated",
                "account_fingerprint": hashlib.sha256(b"local").hexdigest()[:16],
            },
        },
    )
    args = edge.build_parser().parse_args(
        [
            "run",
            "--role",
            "submitter",
            "--check-enrollment",
            "--kind",
            "probe",
            "--hub-url",
            "https://hub.invalid",
            "--session",
            str(path),
            "--state-dir",
            str(tmp_path),
        ]
    )
    with pytest.raises(edge.EdgeError, match="SESSION_INVALID"):
        edge.run_edge_loop(args)


def _while_blocked(s, block, request, change):
    """Only mutate after PostgreSQL confirms that the API is waiting on our tx."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import text

    with ThreadPoolExecutor(max_workers=1) as worker:
        with Session(s.engine) as blocker, blocker.begin():
            block(blocker)
            future = worker.submit(request)
            until = time.monotonic() + 8
            while not blocker.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                )
            ):
                assert not future.done() and time.monotonic() < until, (
                    "lock not reached"
                )
                blocker.execute(text("SELECT pg_stat_clear_snapshot()"))
                time.sleep(0.01)
            change(blocker)
        return future.result(timeout=8)


@pytest.mark.parametrize("stage", ["pickup", "confirm"])
@pytest.mark.parametrize("change", ["revision", "grant", "closed", "unchanged"])
def test_deployment_change_while_waiting_for_budget(
    scenario, monkeypatch, stage, change
):
    from test_judge_channels import _no_authorization

    from app.platform.probe_plans import lock_space

    s = scenario
    p = local_enroll(s, monkeypatch)
    p.headers = issue(s, p)
    queue(s, p)
    register(s, p)
    if stage == "confirm":
        pickup(s, p)

    def request():
        if stage == "confirm":
            return s.c.post(p.route + "/confirm", headers=p.headers)
        return s.c.post(p.poll, headers=p.headers, json={"protocol": "judge-v1"})

    def change_policy(_):
        if change == "revision":
            s.rules["revision"] = str(uuid4())
        elif change == "grant":
            del s.rules["subjects"][p.member]["probe_enrollment"]
        elif change == "closed":
            s.rules["judge_channels"]["probe"] = False
        s.save()

    result = _while_blocked(
        s, lambda db: lock_space(db, s.space), request, change_policy
    )
    if change == "unchanged":
        assert result.status_code == 200
        assert result.json()["confirmed" if stage == "confirm" else "job"]
    else:
        assert result.status_code == 403
    with Session(s.engine) as db:
        sub = db.get(JudgeSubmission, p.row)
        attempt = db.get(ProbeAttempt, p.row)
        if stage == "pickup" and change != "unchanged":
            assert sub.queue_status == "queued" and sub.submitter_id is None
            assert attempt is None
            assert not db.scalar(
                select(ProbeEvent.id).where(
                    ProbeEvent.space_id == s.space,
                    ProbeEvent.kind == "judge_transition",
                )
            )
        elif change == "unchanged":
            assert sub.queue_status == "dispatched" and attempt.state == "uncertain"
            assert bool(
                db.scalar(
                    select(ProbeEvent.id).where(
                        ProbeEvent.space_id == s.space, ProbeEvent.kind == "judge_send"
                    )
                )
            ) == (stage == "confirm")
        else:
            _no_authorization(s, p)


@pytest.mark.parametrize("change", ["revoked", "scope", "expired", "still_valid"])
@pytest.mark.parametrize("blocked_row", ["submission", "operator"])
def test_closed_channel_receipt_waits_for_row_then_checks_parent(
    scenario, monkeypatch, change, blocked_row
):
    from sqlalchemy import func

    from app.platform.models import OpState

    s = scenario
    p = local_enroll(s, monkeypatch)
    p.headers = issue(s, p)
    queue(s, p)
    register(s, p)
    pickup(s, p)
    assert s.c.post(p.route + "/confirm", headers=p.headers).json()["confirmed"]
    s.rules["judge_channels"]["probe"] = False
    s.save()
    receipt = issue(s, p, receipt_only=True)

    def change_key(db):
        cred = db.get(AgentCredential, UUID(p.member))
        if change == "revoked":
            cred.revoked_at = func.now()
        elif change == "scope":
            cred.scopes = ["knowledge:read"]
        elif change == "expired":
            cred.expires_at = func.now()

    def hold_row(db):
        if blocked_row == "submission":
            db.get(JudgeSubmission, p.row, with_for_update=True)
        else:
            assert db.scalar(
                select(OpState)
                .where(OpState.space_id == s.space, OpState.op_slug == s.op)
                .with_for_update()
            )

    result = _while_blocked(
        s,
        hold_row,
        lambda: s.c.post(
            p.route + "/report",
            headers=receipt,
            json={"status": "Pass", "submission_id": "synthetic-wait"},
        ),
        change_key,
    )
    with Session(s.engine) as db:
        sub = db.get(JudgeSubmission, p.row)
        attempt = db.get(ProbeAttempt, p.row)
        node = db.get(JudgeSubmitter, sub.submitter_id)
        if change == "still_valid":
            assert result.status_code == 200
            assert (sub.queue_status, attempt.state, node.daily_used) == (
                "completed",
                "consumed",
                1,
            )
        else:
            assert result.status_code == 403
            assert (sub.queue_status, attempt.state, node.daily_used) == (
                "dispatched",
                "uncertain",
                0,
            )
            assert not sub.submission_id and not sub.status and not attempt.receipt_key
            assert not node.last_submit_at and not db.scalar(
                select(ProbeEvent.id).where(
                    ProbeEvent.space_id == s.space,
                    ProbeEvent.kind == "judge_transition",
                    ProbeEvent.payload["state"].astext == "consumed",
                )
            )


@pytest.mark.parametrize("skip", ["skip_operator", "skip_row"])
def test_skipped_dispatch_does_not_keep_space_lock(scenario, monkeypatch, skip):
    from copy import copy

    from sqlalchemy import text

    from app.platform import judge, material_policy, probe_budget
    from app.platform.models import OpSnapshot, OpState
    from app.platform.probe_plans import digest
    from app.platform.snapshots import SnapshotStore, make_tarball_from_files

    s = scenario
    p = local_enroll(s, monkeypatch)
    p.headers = issue(s, p)
    register(s, p)
    queue(s, p)
    first = p.row
    other = copy(s)
    other.op = "02-confusiontransposed"
    with Session(s.engine) as db, db.begin():
        if skip == "skip_operator":
            now = judge._utcnow()
            db.add(
                ProbeEvent(
                    space_id=s.space,
                    task_id=first,
                    actor_id=UUID(p.member),
                    revision=1,
                    kind="limit",
                    event_key=digest(now.date().isoformat(), "operator", s.op),
                    payload={"limit": 0},
                )
            )
        else:
            row = db.get(JudgeSubmission, first)
            sender = db.scalar(
                select(JudgeSubmitter).where(JudgeSubmitter.space_id == s.space)
            )
            assert (
                probe_budget.reserve_dispatch(db, row, sender, judge._utcnow())
                == "reserved"
            )
        name, sha = s.storage.save_snapshot(
            str(s.space),
            other.op,
            1,
            tarball_bytes=make_tarball_from_files({"base.cpp": b"base"}),
        )
        snap = OpSnapshot(
            space_id=s.space,
            op_slug=other.op,
            rev=1,
            archive_path=name,
            archive_sha256=sha,
        )
        db.add(snap)
        db.flush()
        state = db.scalar(
            select(OpState).where(
                OpState.space_id == s.space, OpState.op_slug == other.op
            )
        )
        state.best_snapshot_id = snap.id
        state.base_rev = 1
    queue(other, p)
    decisions = []
    checks = []
    reserve = probe_budget.reserve_dispatch

    def observe(db, sub, *args, **kwargs):
        answer = reserve(db, sub, *args, **kwargs)
        decisions.append((sub.id, answer))
        return answer

    monkeypatch.setattr(probe_budget, "reserve_dispatch", observe)

    def monitor(obj, attr):
        original = getattr(obj, attr)

        def read(*args, **kwargs):
            if len(decisions) == 1:
                with Session(s.engine) as observer, observer.begin():
                    checks.append(
                        (
                            attr,
                            observer.scalar(
                                text(
                                    "SELECT pg_try_advisory_xact_lock(hashtextextended(:name,0))"
                                ),
                                {"name": f"probe-budget:{s.space}"},
                            ),
                        )
                    )
            return original(*args, **kwargs)

        monkeypatch.setattr(obj, attr, read)

    monitor(material_policy, "policy")
    monitor(SnapshotStore, "read_snapshot")
    pickup(s, p)
    assert decisions == [(first, skip), (p.row, "reserved")]
    assert {kind for kind, _ in checks} == {"policy", "read_snapshot"}
    assert all(free for _, free in checks), checks
    with Session(s.engine) as db:
        assert db.get(JudgeSubmission, first).queue_status == "queued"
        assert db.get(ProbeAttempt, p.row).state == "uncertain"
