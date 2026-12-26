"""Synthetic Judge dispatches only. Never opens an external socket or runs a submit command."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_material_policy import PAST
from test_material_policy import env as env
from test_material_policy import scenario as scenario

from app.platform import material_policy as policy
from app.platform.models import (
    ExperimentRun,
    JudgeSubmission,
    JudgeSubmitter,
    OpConfig,
    OpSnapshot,
    ProbeAttempt,
    ProbeEvent,
)
from app.platform.snapshots import make_tarball_from_files
from clients import apex_edge as edge


def enroll(s, kind="probe"):
    actor = int(kind == "probe")
    member = s.runner if actor else s.admin
    account = "synthetic-" + kind
    node = dict(
        kind=kind,
        label="edge-" + kind,
        account_fingerprint=hashlib.sha256(account.encode()).hexdigest()[:16],
    )
    s.rules["subjects"][member].update(role="submitter", submitter=node)
    s.rules.setdefault("judge_channels", {})[kind] = True
    s.save()
    return SimpleNamespace(
        kind=kind,
        actor=actor,
        node=node,
        account=account,
        headers=s.h(actor),
        member=member,
    )


def queue(s, peer, *, wrong_track=False):
    probe = peer.kind == "probe"
    with Session(s.engine) as db, db.begin():
        snap_id = s.snaps[1]
        cfg = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == s.space, OpConfig.op_slug == s.op
            )
        )
        cfg.auto_promote_main = not probe
        if probe:
            cfg.bench_profile_json = {
                "probe_isolation": {"mode": "strict", "probe_shell_rev": 3}
            }
            payload = make_tarball_from_files(
                {".probe-shell-only": b"1\n", "op_kernel/demo.cpp": b"int demo = 0;\n"}
            )
            name, sha = s.storage.save_snapshot(
                str(s.space), s.op, 3, tarball_bytes=payload
            )
            snap = OpSnapshot(
                space_id=s.space,
                op_slug=s.op,
                rev=3,
                archive_path=name,
                archive_sha256=sha,
                track="main" if wrong_track else "probe_shell",
                summary="[probe_shell:root]",
            )
            db.add(snap)
            db.flush()
            snap_id = snap.id
        run = ExperimentRun(
            space_id=s.space,
            op_slug=s.op,
            level="L1",
            base_rev=1,
            guard_passed=True,
            accuracy_passed=True,
            sanitizer_passed=True,
            snapshot_id=snap_id,
            strategy_tag="probe_only:paired_baseline" if probe else "normal",
            pmu_summary_json={"_probe_only": probe},
        )
        db.add(run)
        db.flush()
        sub = JudgeSubmission(
            space_id=s.space,
            op_slug=s.op,
            action="probe" if probe else "promote_main",
            run_id=run.id,
            snapshot_id=snap_id,
            target_kind=peer.kind,
        )
        db.add(sub)
        db.flush()
        peer.row = sub.id
        peer.route = f"/api/v1/judge/submissions/{sub.id}"
        peer.snapshot = snap_id


def register(s, peer):
    resp = s.c.post(
        "/api/v1/judge/submitters/register",
        headers=peer.headers,
        json=dict(kind=peer.kind, label=peer.node["label"]),
    )
    assert resp.status_code == 201, resp.text
    peer.poll = f"/api/v1/judge/submitters/{resp.json()['id']}/poll"


def pickup(s, peer):
    resp = s.c.post(peer.poll, headers=peer.headers, json={"protocol": "judge-v1"})
    assert resp.status_code == 200, resp.text
    job = resp.json()["job"]
    assert job and job["submission_row_id"] == str(peer.row), resp.text
    return job


def test_explicit_channels_and_scope(scenario):
    s = scenario
    path = "/api/v1/judge/channels"
    assert s.c.get(path, headers=s.h()).json() == {"main": False, "probe": False}
    assert s.c.get(path, headers=s.h(1)).status_code == 403
    peer = enroll(s)
    assert s.c.get(path, headers=s.h()).json() == {"main": False, "probe": True}
    from app.platform import probe_governance

    with Session(s.engine) as db:
        ledger = probe_governance.probe_overview(
            db,
            SimpleNamespace(
                space_id=s.space, agent_id=uuid4(), scopes={"maintainer:write"}
            ),
        )
        assert ledger["budget"]["judge_submissions"]["channels"] == {
            "main": False,
            "probe": True,
        }
        assert ledger["budget"]["judge_submissions"]["external_budget"] is None
    info = s.c.get(path, headers=peer.headers)
    assert info.json()["binding"] == peer.node
    assert "no-store" in info.headers["cache-control"]
    for kind, label, head in [
        ("main", peer.node["label"], peer.headers),
        ("probe", "other", peer.headers),
        ("probe", peer.node["label"], s.h()),
    ]:
        assert (
            s.c.post(
                "/api/v1/judge/submitters/register",
                headers=head,
                json=dict(kind=kind, label=label),
            ).status_code
            == 403
        )
    assert s.c.get(s.url, headers=peer.headers).status_code == 403
    assert (
        s.c.post("/api/v1/workflow/claim", headers=peer.headers, json={}).status_code
        == 403
    )
    assert not policy.external(
        s.space, "main_diagnostic", "diagnostic_main", protected=("snapshot",)
    )
    assert not policy.external(
        s.space, "promotion", "promote_main", protected=("snapshot",)
    )
    assert not policy.external(
        s.space, "pickup", "probe", protected=("snapshot",), unresolved=("unknown",)
    )
    assert not policy.external(s.space, "permit", "probe", protected=("snapshot",))
    assert policy.external(s.space, "probe_only", "probe", protected=("diff_patch",))
    s.rules["subjects"][peer.member]["expires_at"] = PAST
    s.save()
    assert s.c.get(path, headers=peer.headers).status_code == 403
    assert not policy.external(
        s.space, "probe_only", "probe", protected=("diff_patch",)
    )


@pytest.mark.parametrize("broken", ["boolean", "duplicate", "unbound"])
def test_invalid_channel_configuration_fails_closed(scenario, broken):
    s = scenario
    p = enroll(s)
    if broken == "boolean":
        s.rules["judge_channels"]["probe"] = "false"
    elif broken == "duplicate":
        m = enroll(s, "main")
        m.node["account_fingerprint"] = p.node["account_fingerprint"]
    else:
        s.rules["subjects"][p.member]["role"] = "internal"
    s.save()
    assert s.c.get("/api/v1/judge/channels", headers=p.headers).status_code == 403


@pytest.mark.parametrize("kind", ["main", "probe"])
def test_bound_artifacts_and_once_only_send(scenario, kind):
    s = scenario
    p = enroll(s, kind)
    queue(s, p)
    register(s, p)
    assert s.c.post(p.poll, headers=p.headers).status_code == 409
    job = pickup(s, p)
    assert s.c.post(
        p.poll, headers=p.headers, json={"protocol": "judge-v1"}
    ).json() == {"job": None}
    assert s.c.get(s.url, headers=p.headers).status_code == 403
    assert (
        s.c.get(p.route + "/material/" + str(uuid4()), headers=p.headers).status_code
        == 403
    )
    assert s.c.get(job["download_path"], headers=s.h(1 - p.actor)).status_code == 403
    if kind == "main":
        assert s.c.get(job["base_snapshot_url"], headers=p.headers).status_code == 200
    else:
        assert job["probe_gate_verified"] and job["snapshot_track"] == "probe_shell"
        assert (
            s.c.get(
                p.route + "/material/" + str(s.snaps[0]), headers=p.headers
            ).status_code
            == 403
        )
    raw = s.c.get(job["download_path"], headers=p.headers)
    assert raw.status_code == 200, raw.content[:160]
    assert hashlib.sha256(raw.content).hexdigest() == job["snapshot_sha256"]
    assert (
        s.c.post(
            p.route + "/report",
            headers=p.headers,
            json={"status": "Pass", "submission_id": "premature"},
        ).status_code
        == 403
    )
    assert s.c.post(p.route + "/confirm", headers=p.headers).json()["confirmed"]
    assert s.c.post(p.route + "/confirm", headers=p.headers).status_code == 409
    assert s.c.get(job["download_path"], headers=p.headers).status_code == 409
    s.rules["judge_channels"][kind] = False
    s.save()
    assert s.c.post(p.poll, headers=p.headers).status_code == 403
    report = dict(submission_id="synthetic-" + uuid4().hex, status="Pass", score=60)
    resp = s.c.post(p.route + "/report", headers=p.headers, json=report)
    assert resp.status_code == 200, resp.text
    assert s.c.post(p.route + "/report", headers=p.headers, json=report).json()[
        "replayed"
    ]
    with Session(s.engine) as db:
        assert db.get(ProbeAttempt, p.row).state == "consumed"
        assert db.get(JudgeSubmission, p.row).queue_status == "completed"


@pytest.mark.parametrize("change", ["off", "revision", "corrupt", "main_track"])
def test_recheck_before_material_and_send(scenario, change):
    s = scenario
    p = enroll(s)
    queue(s, p)
    register(s, p)
    job = pickup(s, p)
    if change == "off":
        s.rules["judge_channels"]["probe"] = False
    elif change == "revision":
        s.rules["revision"] = str(uuid4())
    else:
        with Session(s.engine) as db, db.begin():
            snap = db.get(OpSnapshot, p.snapshot)
            if change == "corrupt":
                snap.archive_sha256 = "0" * 64
            else:
                snap.track = "main"
    s.save()
    assert s.c.get(job["download_path"], headers=p.headers).status_code == 403
    assert s.c.post(p.route + "/confirm", headers=p.headers).status_code == 403
    with Session(s.engine) as db:
        assert not db.scalar(
            select(ProbeEvent.id).where(
                ProbeEvent.space_id == s.space, ProbeEvent.kind == "judge_send"
            )
        )


def test_wrong_track_never_charged_or_sent(scenario):
    s = scenario
    p = enroll(s)
    queue(s, p, wrong_track=True)
    register(s, p)
    assert s.c.post(
        p.poll, headers=p.headers, json={"protocol": "judge-v1"}
    ).json() == {"job": None}
    with Session(s.engine) as db:
        assert db.get(ProbeAttempt, p.row) is None
        assert db.get(JudgeSubmission, p.row).queue_status == "canceled"


@pytest.mark.parametrize(
    "kind,mode",
    [
        ("probe", "normal"),
        ("probe", "interrupted"),
        ("main", "normal"),
        ("main", "id-only"),
        ("main", "rc-error"),
        ("main", "no-id"),
    ],
)
def test_edge_cli_once_no_network(scenario, kind, mode, tmp_path, monkeypatch):
    """Run the downloaded script with the actual Hub routes and two fake transports."""
    import io
    import signal
    from urllib.parse import urlsplit

    s = scenario
    p = enroll(s, kind)
    queue(s, p)
    script = s.c.get("/api/v1/edge/apex_edge.py")
    assert script.status_code == 200
    assert script.text == Path(edge.__file__).read_text("utf-8")
    monkeypatch.setenv("APEX_EDGE_JUDGE_KIND", kind)
    monkeypatch.delenv("APEX_JUDGE_TOKEN", raising=False)
    if mode == "interrupted":
        monkeypatch.delenv("APEX_HUB_TOKEN", raising=False)
        monkeypatch.setenv("APEX_JUDGE_TOKEN", p.headers["Authorization"].split()[1])
    else:
        monkeypatch.setenv("APEX_HUB_TOKEN", p.headers["Authorization"].split()[1])
    sess = tmp_path / "session.json"
    sess.write_text(
        json.dumps(
            dict(
                user_id=p.account,
                cookies=[dict(name="demo", value="local-cookie-only")],
            )
        )
    )
    log = []
    sent = []

    class Transport:
        def open(self, req, **kw):
            url = urlsplit(req.full_url)
            if url.hostname == "hub.invalid":
                log.append(url.path)
                assert "local-cookie-only" not in str(req.data) and not req.get_header(
                    "Cookie"
                )
                res = s.c.request(
                    req.method,
                    url.path,
                    content=req.data,
                    headers=dict(req.header_items()),
                )
                assert res.status_code in {200, 201}, res.text
                data = res.content
            else:
                assert kind == "probe" and url.hostname == "judge.invalid"
                assert not req.get_header("Authorization")
                if url.path.endswith("/template"):
                    result = {
                        "files": [{"path": "op_kernel/demo.cpp", "editable": True}]
                    }
                elif url.path == "/api/submissions/submit":
                    assert log[-1].endswith("/confirm")
                    sent.append(json.loads(req.data)["files"])
                    result = {"data": {"submissionId": "demo-123"}}
                else:
                    assert url.path == "/api/submissions/demo-123"
                    if mode == "interrupted":
                        raise OSError("local-cookie-only")
                    result = {"status": "Pass", "score": 62}
                data = json.dumps(result).encode()
            fp = io.BytesIO(data)
            fp.headers = {}
            return fp

    def custom(cmd, **opts):
        assert cmd == ["fake-submit"] and log[-1].endswith("/confirm")
        assert (
            Path(opts["env"]["APEX_WORKDIR"]) / "demo.h"
        ).read_text().strip() == "private-fixture-marker"
        assert not {
            "APEX_JUDGE_TOKEN",
            "APEX_HUB_TOKEN",
            "APEX_EDGE_JUDGE_KIND",
        }.intersection(opts["env"])
        sent.append(cmd)
        if mode in {"id-only", "rc-error", "no-id"}:
            result = {} if mode == "no-id" else {"submission_id": "demo-456"}
            return (int(mode == "rc-error"), json.dumps(result), "local-cookie-only", 0)
        return (
            0,
            json.dumps(dict(submission_id="demo-456", score=61, status="Pass")),
            "",
            0,
        )

    monkeypatch.setattr(edge, "CANNJUDGE_BASE_URL", "https://judge.invalid")
    monkeypatch.setattr(edge, "build_opener", lambda *a: Transport())
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    orig = edge._run_cmd_with_capture
    monkeypatch.setattr(
        edge,
        "_run_cmd_with_capture",
        lambda cmd, **kw: (
            custom(cmd, **kw) if cmd == ["fake-submit"] else orig(cmd, **kw)
        ),
    )
    cmd = [
        "run",
        "--once",
        "--role",
        "submitter",
        "--kind",
        kind,
        "--hub-url",
        "https://hub.invalid",
        "--session",
        str(sess),
        "--state-dir",
        str(tmp_path),
    ]
    if kind == "main":
        cmd += ["--submit-cmd", "fake-submit"]
    assert edge.main(cmd) == 0
    assert log[-1] == p.route + "/report" and len(sent) == 1
    assert log.count(p.route + "/confirm") == 1
    with Session(s.engine) as db:
        row = db.get(JudgeSubmission, p.row)
        if mode != "normal":
            assert row.status == "PENDING_RECONCILIATION"
            expected = (
                None
                if mode == "no-id"
                else "demo-123"
                if kind == "probe"
                else "demo-456"
            )
            assert row.submission_id == expected and row.queue_status == "dispatched"
            assert db.get(ProbeAttempt, p.row).state == "uncertain"
        else:
            assert row.status == "Pass"


@pytest.mark.parametrize("entry", ["submitter", "both"])
@pytest.mark.parametrize("daemon", [False, True])
def test_edge_closed_before_io(monkeypatch, entry, daemon):
    monkeypatch.delenv("APEX_EDGE_JUDGE_KIND", raising=False)
    monkeypatch.setattr(edge, "build_opener", lambda *a: pytest.fail("network"))
    monkeypatch.setattr(
        edge, "read_session_metadata", lambda *a: pytest.fail("cookie access")
    )
    monkeypatch.setattr(
        edge, "_stop_pid", lambda *a: pytest.fail("stopped previous daemon")
    )
    assert (
        edge.main(
            ["run", "--role", entry, "--kind", "probe"]
            + (["--daemon"] if daemon else [])
        )
        == 1
    )


def test_no_mixed_credentials_or_wrong_account(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_EDGE_JUDGE_KIND", "main")
    monkeypatch.setenv("APEX_HUB_TOKEN", "primary")
    monkeypatch.setenv("APEX_JUDGE_TOKEN", "primary")
    with pytest.raises(edge.EdgeError, match="SEPARATE_JUDGE_TOKEN_REQUIRED"):
        edge._prepare_submitter(SimpleNamespace(kind="main", role="both", token=""))
    with pytest.raises(edge.EdgeError, match="EXTERNAL_GATE_DISABLED"):
        edge._require_local_channel("probe")
    session = tmp_path / "session.json"
    session.write_text(json.dumps({"user_id": "other"}))
    client = SimpleNamespace(
        request_json=lambda *a: {
            "main": True,
            "binding": {
                "label": "node",
                "kind": "main",
                "account_fingerprint": "0" * 16,
            },
        }
    )
    with pytest.raises(edge.EdgeError, match="SUBMITTER_ACCOUNT_MISMATCH"):
        edge._judge_identity(client, "main", session, state_dir=tmp_path)


@pytest.mark.parametrize(
    "flag",
    [
        "auto_promote_main",
        "rollback_locked",
        "guard_passed",
        "accuracy_passed",
        "sanitizer_passed",
        "daily_reserve_count",
        "problem_object_id",
    ],
)
def test_live_promotion_rechecked_on_send(scenario, flag):
    s = scenario
    p = enroll(s, "main")
    queue(s, p)
    register(s, p)
    job = pickup(s, p)
    with Session(s.engine) as db, db.begin():
        sub = db.get(JudgeSubmission, p.row)
        cfg = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == s.space, OpConfig.op_slug == s.op
            )
        )
        if flag == "problem_object_id":
            cfg.bench_profile_json = {"problem_object_id": "ab" * 12}
        elif flag == "daily_reserve_count":
            cfg.daily_reserve_count = db.get(
                JudgeSubmitter, sub.submitter_id
            ).daily_limit
        elif flag.endswith("_passed"):
            setattr(db.get(ExperimentRun, sub.run_id), flag, False)
        else:
            setattr(cfg, flag, flag == "rollback_locked")
    assert s.c.get(job["download_path"], headers=p.headers).status_code == 403
    assert s.c.post(p.route + "/confirm", headers=p.headers).status_code == 403


def test_locked_promotion_waits_and_preserves_rollback(scenario):
    s = scenario
    p = enroll(s, "main")
    queue(s, p)
    register(s, p)
    with Session(s.engine) as db, db.begin():
        cfg = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == s.space, OpConfig.op_slug == s.op
            )
        )
        cfg.rollback_locked = True
    assert s.c.post(
        p.poll, headers=p.headers, json={"protocol": "judge-v1"}
    ).json() == {"job": None}
    with Session(s.engine) as db, db.begin():
        assert db.get(ProbeAttempt, p.row) is None
        sub = JudgeSubmission(
            space_id=s.space,
            op_slug=s.op,
            action="rollback_main",
            target_kind="main",
            snapshot_id=s.snaps[0],
        )
        db.add(sub)
        db.flush()
        p.row = sub.id
    assert pickup(s, p)["action"] == "rollback_main"


def test_concurrent_main_reserve_is_serialized_across_labels(scenario):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime
    from threading import Barrier

    from app.platform.probe_budget import reserve_dispatch

    s = scenario
    pairs = []
    for label in ("a", "b"):
        p = SimpleNamespace(kind="main")
        queue(s, p)
        with Session(s.engine) as db, db.begin():
            sender = JudgeSubmitter(space_id=s.space, kind="main", label=label)
            db.add(sender)
            db.flush()
            pairs.append((p.row, sender.id))
    ready = Barrier(2, timeout=8)

    def reserve(pair):
        with Session(s.engine) as db, db.begin():
            row = db.get(JudgeSubmission, pair[0], with_for_update=True)
            sender = db.get(JudgeSubmitter, pair[1], with_for_update=True)
            ready.wait()
            result = reserve_dispatch(db, row, sender, datetime.now(UTC))
            if result == "reserved":
                row.queue_status = "dispatched"
                row.submitter_id = sender.id
            return result

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(reserve, pairs)) == ["blocked", "reserved"]


def test_pending_main_neither_rolls_back_nor_reuses_receipt(scenario):
    s = scenario
    p = enroll(s, "main")
    queue(s, p)
    register(s, p)
    pickup(s, p)
    assert s.c.post(p.route + "/confirm", headers=p.headers).status_code == 200

    def report(status, sid="demo-main"):
        return s.c.post(
            p.route + "/report",
            headers=p.headers,
            json={"submission_id": sid, "status": status},
        )

    for status in ("Pending", "Running", "PENDING_RECONCILIATION", "Unknown"):
        assert report(status).json()["queue_status"] == "dispatched"
    assert report("Pass", "another-id").status_code == 409
    with Session(s.engine) as db:
        assert db.get(ProbeAttempt, p.row).state == "uncertain"
        assert not db.scalar(
            select(JudgeSubmission.id).where(
                JudgeSubmission.space_id == s.space,
                JudgeSubmission.action == "rollback_main",
            )
        )
    assert report("Pass").json()["status"] == "Pass"
    with Session(s.engine) as db:
        assert db.get(JudgeSubmission, p.row).queue_status == "completed"
        assert db.get(ProbeAttempt, p.row).state == "consumed"


def test_receipts_do_not_transfer_with_reassigned_label(scenario):
    s = scenario
    p = enroll(s)
    queue(s, p)
    register(s, p)
    pickup(s, p)
    assert s.c.post(p.route + "/confirm", headers=p.headers).status_code == 200
    s.rules["subjects"][s.admin] = s.rules["subjects"].pop(s.runner)
    s.save()
    res = s.c.post(
        p.route + "/report",
        headers=s.h(),
        json={"status": "Pass", "submission_id": "claimed"},
    )
    assert (
        res.status_code == 403 and res.json()["code"] == "SUBMITTER_IDENTITY_MISMATCH"
    )


def test_legacy_receipt_after_lane_activation(scenario):
    from datetime import UTC, datetime

    from app.platform.probe_budget import reserve_dispatch

    s = scenario
    p = enroll(s)
    queue(s, p)
    with Session(s.engine) as db, db.begin():
        sender = JudgeSubmitter(space_id=s.space, kind="probe", label=p.node["label"])
        db.add(sender)
        db.flush()
        sub = db.get(JudgeSubmission, p.row)
        now = datetime.now(UTC)
        assert reserve_dispatch(db, sub, sender, now) == "reserved"
        sub.submitter_id = sender.id
        sub.dispatched_at = now
        sub.queue_status = "dispatched"
    body = {"status": "Pass", "submission_id": "legacy-id", "score": 50}
    assert (
        s.c.post(p.route + "/report", headers=p.headers, json=body).status_code == 403
    )
    assert s.c.post(p.route + "/report", headers=s.h(), json=body).status_code == 200


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "bom",
        "crlf",
        "traversal",
        "duplicate",
        "malformed",
        "no_editable",
        "timeout",
    ],
)
def test_builtin_template_and_receipt_boundary(case, tmp_path, monkeypatch):
    import io

    code = tmp_path / "job"
    code.mkdir()
    (code / "demo.cpp").write_bytes(b"int demo;\n")
    (tmp_path / "outside").write_bytes(b"private")
    session = tmp_path / "session.json"
    session.write_text(
        json.dumps({"user_id": "test", "cookies": [{"name": "test", "value": "test"}]})
    )
    items = [
        {"path": "demo.cpp", "editable": True},
        {"path": "ro.h", "editable": False, "content": "demo\n"},
    ]
    if case != "missing":
        (code / "ro.h").write_bytes(
            {"bom": b"\xef\xbb\xbfdemo\n", "crlf": b"demo\r\n"}.get(case, b"demo\n")
        )
    if case == "traversal":
        items[0]["path"] = "../outside"
    if case == "duplicate":
        items.append(items[0])
    if case == "malformed":
        items.append({})
    if case == "no_editable":
        items.pop(0)
    events = []

    class Transport:
        def open(self, req, **kw):
            if "/template?" in req.full_url:
                result = {"files": items}
            elif req.method == "POST":
                events.append("sent")
                result = {"data": {"submissionId": "pending-123"}}
            else:
                result = {"status": "Running"}
            return io.BytesIO(json.dumps(result).encode())

    monkeypatch.setenv("APEX_EDGE_JUDGE_KIND", "main")
    monkeypatch.setattr(edge, "build_opener", lambda *a: Transport())
    clock = iter([0, 100])
    monkeypatch.setattr(edge, "time", SimpleNamespace(monotonic=lambda: next(clock)))

    def submit():
        return edge._builtin_cannjudge_submit(
            code_dir=code,
            session_path=session,
            problem_id="01",
            timeout_sec=60,
            kind="main",
            account_fingerprint=hashlib.sha256(b"test").hexdigest()[:16],
            confirm=lambda: events.append("confirm"),
            on_received=events.append,
        )

    if case == "timeout":
        assert submit() == {
            "submission_id": "pending-123",
            "status": "PENDING_RECONCILIATION",
        }
        assert events == ["confirm", "sent", "pending-123"]
    else:
        with pytest.raises(
            edge.EdgeError, match="READONLY_TEMPLATE_MODIFIED|INVALID_TEMPLATE"
        ):
            submit()
        assert events == []


@pytest.mark.parametrize("orphan", [False, True])
def test_legacy_rows_do_not_poison_other_probe_work(scenario, orphan):
    from test_material_policy import PATCH

    from app.errors import ApiError
    from app.platform import workflow

    s = scenario
    p = enroll(s)
    with Session(s.engine) as db, db.begin():
        cfg = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == s.space, OpConfig.op_slug == s.op
            )
        )
        cfg.bench_profile_json = {"probe_isolation": {"mode": "legacy"}}
        with pytest.raises(ApiError, match="外发"):
            workflow.submit_probe_only(
                db,
                s.space,
                op_slug=s.op,
                agent_id=s.runner,
                actor_name="agent",
                user_id=None,
                base_rev=1,
                diff_patch=PATCH,
                force=True,
            )
        assert not db.scalar(
            select(JudgeSubmission.id).where(JudgeSubmission.space_id == s.space)
        )
        # Simulate a pre-upgrade row from a different operator with a live main snapshot.
        other = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == s.space, OpConfig.op_slug != s.op
            )
        )
        other.bench_profile_json = {"probe_isolation": {"mode": "legacy"}}
        name, sha = s.storage.save_snapshot(
            str(s.space),
            other.op_slug,
            1,
            tarball_bytes=make_tarball_from_files({"demo.h": b"private"}),
        )
        snap = OpSnapshot(
            space_id=s.space,
            op_slug=other.op_slug,
            rev=1,
            archive_path=name,
            archive_sha256=sha,
        )
        db.add(snap)
        db.flush()
        run = ExperimentRun(
            space_id=s.space,
            op_slug=other.op_slug,
            level="L1",
            base_rev=1,
            snapshot_id=snap.id,
            strategy_tag="probe_only:base_reanchor",
            pmu_summary_json={"_probe_only": True},
        )
        db.add(run)
        db.flush()
        old = JudgeSubmission(
            space_id=s.space,
            op_slug=other.op_slug,
            action="probe",
            target_kind="probe",
            run_id=run.id,
            snapshot_id=snap.id,
        )
        if orphan:
            old.snapshot_id = None
        db.add(old)
        db.flush()
        old_id = old.id
    queue(s, p)
    register(s, p)
    pickup(s, p)
    with Session(s.engine) as db:
        assert db.get(JudgeSubmission, old_id).queue_status == "queued"
        assert db.get(ProbeAttempt, old_id) is None


def test_exhausted_account_idles_before_pickup_and_blocks_confirmation(scenario):
    s = scenario
    p = enroll(s)
    queue(s, p)
    register(s, p)

    def exhaust(full):
        with Session(s.engine) as db, db.begin():
            sender = db.scalar(
                select(JudgeSubmitter).where(
                    JudgeSubmitter.space_id == s.space,
                    JudgeSubmitter.label == p.node["label"],
                )
            )
            sender.daily_used = sender.daily_limit if full else 0

    exhaust(True)
    assert s.c.post(
        p.poll, headers=p.headers, json={"protocol": "judge-v1"}
    ).json() == {"job": None}
    exhaust(False)
    pickup(s, p)
    exhaust(True)
    assert s.c.post(p.route + "/confirm", headers=p.headers).status_code == 403


def test_registration_does_not_reopen_reserved_main_quota(scenario):
    from datetime import UTC, datetime

    from app.platform.probe_budget import reserve_dispatch, settle_dispatch

    s = scenario
    p = enroll(s, "main")
    register(s, p)
    queue(s, p)
    with Session(s.engine) as db, db.begin():
        sender = db.scalar(
            select(JudgeSubmitter).where(
                JudgeSubmitter.space_id == s.space,
                JudgeSubmitter.label == p.node["label"],
            )
        )
        cfg = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == s.space, OpConfig.op_slug == s.op
            )
        )
        cfg.daily_reserve_count = sender.daily_limit - 1
        prior = db.get(JudgeSubmission, p.row)
        now = datetime.now(UTC)
        assert reserve_dispatch(db, prior, sender, now) == "reserved"
        prior.queue_status = "completed"
        prior.submission_id = "previous"
        prior.submitter_id = sender.id
        settle_dispatch(db, prior, now)
    queue(s, p)
    register(s, p)
    assert s.c.post(
        p.poll, headers=p.headers, json={"protocol": "judge-v1"}
    ).json() == {"job": None}
    with Session(s.engine) as db:
        assert db.get(ProbeAttempt, p.row) is None


@pytest.mark.parametrize("role", ["submitter", "both"])
def test_daemon_inherits_only_selected_credentials(role, tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_JUDGE_TOKEN", "dedicated")
    monkeypatch.setenv("APEX_EDGE_JUDGE_KIND", "probe")
    monkeypatch.setattr(
        edge, "_judge_identity", lambda *a, **kw: ({"label": "test"}, {})
    )
    monkeypatch.setattr(edge, "_guard_submitter_account_isolation", lambda *a, **kw: {})
    captured = []

    def spawn(cmd, **kwargs):
        assert "explicit" not in cmd and "dedicated" not in cmd
        child = kwargs["env"]
        assert child["APEX_HUB_TOKEN"] == "explicit"
        assert child.get("APEX_JUDGE_TOKEN") == (
            "dedicated" if role == "both" else None
        )
        captured.append(cmd)
        return SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(edge.subprocess, "Popen", spawn)
    assert (
        edge.main(
            [
                "run",
                "--role",
                role,
                "--kind",
                "probe",
                "--token",
                "explicit",
                "--daemon",
                "--once",
                "--hub-url",
                "https://hub.invalid",
                "--state-dir",
                str(tmp_path),
            ]
        )
        == 0
    )
    assert len(captured) == 1
