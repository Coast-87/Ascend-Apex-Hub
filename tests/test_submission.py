"""No external calls. The H11 operator slug is the only non-synthetic fixture field."""

import hashlib
import http.client
import io
import json
import os
import threading
import time
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.admin import create_private_space, issue_token
from app.auth import SCOPES, token_digest
from app.models import AgentCredential, UserMembership
from app.platform.models import User
from clients import apex_submit as cli

OP = "05-multilabelmarginloss"
UID = "synthetic-main-account"
SRC = "op_kernel/synthetic.cpp"
RO = "op_host/synthetic_def.cpp"
CODE = "float run(float *x, int n) { float r=0; for (int k=0;k<n;++k) r += x[k]; return r; }"
SHELL = "static unsigned int test(unsigned int x) { return (x << 4) & 255u; }"
PUBLIC = "template<class T> struct X { T* t; inline void y() { if (t != nullptr) *t = T(); }};"
FILES = {SRC: CODE, RO: "\ufeff// readonly\r\n"}
TEMPLATE = [
    {"path": SRC, "editable": True, "content": ""},
    {"path": RO, "editable": False, "content": FILES[RO]},
]
REFERENCE = {
    "problem_id": "synthetic-05",
    "template": TEMPLATE,
    "public": {SRC: PUBLIC},
    "probe_shell": {SRC: SHELL},
}
API = "/api/v1"
REF_PATH = f"{API}/submissions/reference/{OP}"
OPS = f"{API}/ledger/ops/{OP}"


def preflight(**changes):
    profile = {
        "template": TEMPLATE,
        "problem_id": "synthetic-05",
        "references": [list(cli.fingerprints({SRC: PUBLIC}, [SRC]))],
        "windows": [],
        "shell_sha256": cli.digest({SRC: SHELL}),
        "shell_lines": cli.shell_lines({SRC: SHELL}),
    }
    defaults = dict(
        profile=profile,
        files=FILES,
        track="main",
        shell_sha256=None,
        user_id=UID,
        expires=datetime.now(UTC) + timedelta(hours=2),
    )
    return cli.preflight(**{**defaults, **changes})


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"expires": datetime.now(UTC) - timedelta(seconds=1)}, "COOKIE_EXPIRING"),
        ({"expires": datetime.now(UTC) + timedelta(hours=1)}, "COOKIE_EXPIRING"),
        (
            {"files": {**FILES, RO: FILES[RO].replace("\r", "")}},
            "READONLY_TEMPLATE_MODIFIED",
        ),
        ({"files": {**FILES, SRC: CODE + "\n#define XraySpin 1"}}, "DEBUG_MARKER"),
        ({"files": {**FILES, SRC: CODE + "\n#define DEBUG_NPU 1"}}, "DEBUG_MARKER"),
        ({"files": {**FILES, SRC: CODE + "算" * 240000}}, "JSON_TOO_LARGE"),
        ({"files": {**FILES, SRC: PUBLIC}}, "SIMILARITY_BLOCKED"),
        ({"track": "probe"}, "TRACK_MISMATCH"),
        ({"shell_sha256": "a" * 64}, "TRACK_MISMATCH"),
        ({"track": "probe", "shell_sha256": cli.digest({SRC: SHELL})}, "SHELL_LINEAGE"),
    ],
)
def test_local_preflight_blocks_under_two_seconds(changes, code):
    start = time.monotonic()
    with pytest.raises(cli.Rejected) as caught:
        preflight(**changes)
    assert caught.value.code == code
    assert time.monotonic() - start < 2


def test_winnowing_boundary_and_exact_json_size():
    assert cli.winnow_fingerprints(["ID"] * 6) == set()
    assert len(cli.winnow_fingerprints(["ID"] * 7)) == 1
    cli.check_similarity(set(range(100)), [range(34)])
    with pytest.raises(cli.Rejected, match="35%"):
        cli.check_similarity(set(range(100)), [range(35)])
    large = set(range(200))
    small = set(range(40)) | set(range(200, 260))
    cli.check_similarity(large, [small])  # Public comparison is still one-way.
    for marks, opposite in ((large, small), (small, large)):
        with pytest.raises(cli.Rejected, match="35%"):
            cli.check_similarity(marks, [opposite], cross_track=True)
    cli.check_similarity(
        large, [set(range(34)) | set(range(200, 266))], cross_track=True
    )
    with pytest.raises(cli.Rejected, match="35%"):
        cli.check_similarity(
            large, [set(range(35)) | set(range(200, 265))], cross_track=True
        )
    padding = cli.LIMIT - len(cli.encode(preflight()))
    with pytest.raises(cli.Rejected, match="700 KB"):
        preflight(files={**FILES, SRC: CODE + " " * padding})
    start = time.monotonic()
    accepted = preflight(files={**FILES, SRC: CODE + " " * (padding - 1)})
    assert len(cli.encode(accepted)) == cli.LIMIT - 1
    assert time.monotonic() - start < 2


def test_template_read_preserves_bom_and_crlf(tmp_path):
    for path, content in FILES.items():
        file = tmp_path / path
        file.parent.mkdir()
        file.write_bytes(content.encode())
    assert cli.read_files(tmp_path, TEMPLATE) == FILES
    with pytest.raises(cli.Rejected):
        cli.validate_template([*TEMPLATE, {**TEMPLATE[0], "path": "../outside"}])


def test_shell_requires_every_line_in_place_and_in_order():
    extra = "op_host/synthetic.cpp"
    shell = {SRC: "a();\nb();\nb();\n", extra: "c();\n"}
    profile = {"shell_lines": cli.shell_lines(shell)}
    cli.check_shell(
        {extra: shell[extra], SRC: "a();\n" + "y();\n" * 120 + "b();\nb();\n"},
        [extra, SRC],
        profile,
    )
    for candidate in (
        {**shell, SRC: "a();\n"},
        {**shell, SRC: "a();\nb();\n"},
        {**shell, SRC: "b();\na();\nb();\n"},
        {SRC: shell[SRC] + shell[extra], extra: "y();\n"},
        {**shell, SRC: shell[SRC] + "y();\n" * 121},
    ):
        with pytest.raises(cli.Rejected, match="独立壳"):
            cli.check_shell(candidate, [SRC, extra], profile)


@pytest.mark.parametrize(
    "default,explicit", [("b1", None), ("b2", None), ("b2", "b1"), ("b2", "b2")]
)
def test_cli_pins_reference_batch_without_reading_catalog(
    tmp_path, monkeypatch, default, explicit
):
    origin = "https://synthetic.invalid"
    monkeypatch.setenv("APEX_HUB_URL", origin)
    monkeypatch.setenv("APEX_HUB_TOKEN", "synthetic")
    monkeypatch.setattr(
        cli,
        "read_identity",
        lambda path: (UID, datetime.now(UTC) + timedelta(hours=2), ""),
    )
    selected = explicit or default
    for path, content in FILES.items():
        file = tmp_path / path
        file.parent.mkdir()
        file.write_bytes(content.encode())
    tests = tmp_path / "tests.json"
    tests.write_text('{"synthetic":true}')
    calls = []

    def request(url, headers, data=None):
        calls.append(url)
        if url == origin + REF_PATH + "?track=main":
            assert headers.get("X-Apex-Batch") == explicit
            assert data is None
            return {
                **REFERENCE,
                "batch_id": selected,
                "evaluation_round_id": 1,
                "problem_version_id": 1,
                "revision": 4,
                "references": [list(cli.fingerprints({SRC: PUBLIC}, [SRC]))],
                "windows": [],
                "reference_sha256": "0" * 64,
            }
        assert url == origin + API + "/submissions/check"
        assert headers["X-Apex-Batch"] == selected
        assert headers["X-Apex-Revision"] == "4"
        assert headers["X-Apex-Round"] == "1"
        assert data["confirm_submit"] is False
        return {"allowed": True}

    monkeypatch.setattr(cli, "request", request)
    args = [
        "--track",
        "main",
        "--op",
        OP,
        "--project",
        str(tmp_path),
        "--tests",
        str(tests),
        "--git-parent",
        "a" * 40,
    ]
    if explicit:
        args += ["--batch", explicit]
    assert cli.main(args) == 0
    assert len(calls) == 2


@pytest.mark.parametrize("code", ["BATCH_READ_ONLY", "BATCH_CHANGED"])
def test_cli_does_not_fallback_or_submit_when_reference_is_unusable(
    monkeypatch, capsys, code
):
    origin = "https://synthetic.invalid"
    monkeypatch.setenv("APEX_HUB_URL", origin)
    monkeypatch.setenv("APEX_HUB_TOKEN", "synthetic")
    monkeypatch.setenv("APEX_EDGE_JUDGE_KIND", "main")
    monkeypatch.setattr(
        cli,
        "read_identity",
        lambda path: (UID, datetime.now(UTC) + timedelta(hours=2), ""),
    )
    calls = []

    def request(url, headers, data=None):
        calls.append(url)
        assert url == origin + REF_PATH + "?track=main"
        assert headers["X-Apex-Batch"] == "b1"
        if code == "BATCH_READ_ONLY":
            raise cli.Rejected(code, "已归档")
        return dict(
            batch_id="b2", evaluation_round_id=1, problem_version_id=1, revision=1
        )

    monkeypatch.setattr(cli, "request", request)
    args = [
        "--track",
        "main",
        "--op",
        OP,
        "--batch",
        "b1",
        "--confirm-submit",
        "--note",
        "synthetic",
    ]
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)["code"] == code
    assert len(calls) == 1


@pytest.mark.parametrize(
    "scope",
    [
        None,
        {"batch_id": "b1", "evaluation_round_id": 2, "problem_version_id": 3},
        {"batch_id": "b2", "evaluation_round_id": 3, "problem_version_id": 2},
    ],
)
def test_resume_uses_only_original_batch_and_scope(tmp_path, monkeypatch, scope):
    origin = "https://synthetic.invalid"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APEX_HUB_URL", origin)
    monkeypatch.setenv("APEX_HUB_TOKEN", "synthetic")
    monkeypatch.setattr(
        cli,
        "read_identity",
        lambda path: (UID, datetime.now(UTC) + timedelta(hours=2), ""),
    )
    key = str(uuid4())
    row_id = str(uuid4())
    record = {
        "request": key,
        "body": {"op_slug": OP, "track": "main"},
        "hub": origin,
        "account": hashlib.sha256(UID.encode()).hexdigest()[:16],
        "problem_id": REFERENCE["problem_id"],
        "id": row_id,
        "submission_id": "synthetic-pending",
    }
    if scope:
        record["scope"] = scope
    path = tmp_path / ".apex-submit" / f"{key}.json"
    cli.backup(path, record)
    original = scope or {
        "batch_id": "b1",
        "evaluation_round_id": 1,
        "problem_version_id": 1,
    }
    calls = []

    def request(url, headers, data=None):
        calls.append(url)
        if url == cli.JUDGE + "/api/submissions/synthetic-pending":
            return {"status": "Pass", "score": 35}
        assert headers["X-Apex-Batch"] == original["batch_id"]
        assert headers["X-Apex-Round"] == str(original["evaluation_round_id"])
        if url == origin + API + "/submissions/requests/" + key:
            return {"id": row_id, "submission_id": "synthetic-pending"}
        assert url == origin + API + "/submissions/report"
        assert data["id"] == row_id
        return data

    monkeypatch.setattr(cli, "request", request)
    args = ["--op", OP, "--track", "main", "--resume", key]
    other = "b2" if original["batch_id"] == "b1" else "b1"
    for flag, value in [
        ("--batch", other),
        ("--round", "4"),
        ("--problem-version", "4"),
    ]:
        assert cli.main([*args, flag, value]) == 1
        assert not calls
        assert json.loads(path.read_bytes()) == record
    assert cli.main(args) == 0
    assert json.loads(path.read_bytes())["final"]["result"] == "AC"


def test_resume_verifies_judge_identity_before_any_write(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HUB_URL", "https://synthetic.invalid")
    monkeypatch.setenv("APEX_HUB_TOKEN", "synthetic")
    key = uuid4()
    args = SimpleNamespace(
        op=OP,
        track="main",
        resume=key,
        submission_id="ok",
        timeout=1,
        confirm_not_received=False,
    )
    submitter = cli.Submitter(args)
    submitter.directory = tmp_path
    path = tmp_path / f"{key}.json"
    user_hash = hashlib.sha256(UID.encode()).hexdigest()[:16]
    record = {
        "request": str(key),
        "body": {"op_slug": OP, "track": "main"},
        "hub": submitter.origin,
        "account": user_hash,
        "problem_id": REFERENCE["problem_id"],
    }
    cli.backup(path, record)
    written = []
    row = str(uuid4())

    def hub(endpoint, data=None):
        if endpoint == f"/submissions/requests/{key}":
            return {"id": row, "submission_id": None}
        assert endpoint == "/submissions/report"
        written.append(data)
        return data

    receipt = {
        "_id": "ok",
        "user_id": UID,
        "problem_id": REFERENCE["problem_id"],
        "status": "Pass",
        "score": 35,
    }
    submitter.hub = hub
    received = {}
    submitter.scope["batch_id"] = "b2"
    with pytest.raises(cli.Rejected, match="工作空间"):
        submitter.reconcile(key, user_hash)
    submitter.scope["batch_id"] = "b1"
    assert not written and json.loads(path.read_bytes()) == record

    def judge(endpoint):
        assert endpoint == "submissions/ok"
        return {"data": received}

    submitter.judge = judge
    for field in ("_id", "problem_id", "user_id"):
        for wrong in ("different", None):
            received = {**receipt, field: wrong}
            with pytest.raises(cli.Rejected, match="回执"):
                submitter.reconcile(key, user_hash)
            assert not written and json.loads(path.read_bytes()) == record
    received = receipt
    assert submitter.reconcile(key, user_hash)["result"] == "AC"
    assert [r["result"] for r in written] == ["PENDING", "AC"]
    assert json.loads(path.read_bytes())["submission_id"] == "ok"
    args.submission_id = "wrong"
    with pytest.raises(cli.Rejected, match="补录"):
        submitter.reconcile(key, user_hash)
    assert len(written) == 2


def test_contiguous_lines_gate_and_symlink(tmp_path):
    lines = [f"x[{i}] = 1;" for i in range(25)]
    code = "\n".join(lines)
    assert not cli.line_windows({SRC: "\n".join(lines[:-1])}, [SRC])
    profile = {
        "template": TEMPLATE,
        "problem_id": "synthetic-05",
        "references": [list(cli.fingerprints({SRC: code}, [SRC]))],
        "windows": list(cli.line_windows({SRC: code}, [SRC])),
    }
    candidate = {
        **FILES,
        SRC: CODE + "\n" + code.replace("= 1;", "=1; // comment") + "\n" + PUBLIC,
    }
    cli.check_similarity(cli.fingerprints(candidate, [SRC]), profile["references"])
    with pytest.raises(cli.Rejected, match="25"):
        preflight(profile=profile, files=candidate)
    marker = tmp_path / ".probe-shell-only"
    outside = tmp_path / "other"
    outside.write_text(cli.digest({SRC: SHELL}))
    marker.symlink_to(outside)
    with pytest.raises(cli.Rejected, match="符号链接"):
        cli.shell_marker(tmp_path)


@pytest.mark.parametrize(
    "data",
    [
        {"tests": {"cookies": [{"name": "cannjudge_auth", "value": "synthetic"}]}},
        {"receipt": {"log": "cannjudge_auth=synthetic"}},
        {"files": {SRC: "\x00"}},
        {"tests": {"measurement": float("nan")}},
    ],
)
def test_sensitive_or_invalid_material_fails_closed(data):
    with pytest.raises(cli.Rejected):
        cli.validate_material(data)


@pytest.mark.parametrize("batch", [None, "b1", "b2"])
def test_web_bridge_accepts_only_bound_origin_and_operator(monkeypatch, batch):
    origin = "https://synthetic.invalid"
    monkeypatch.setenv("APEX_HUB_URL", origin)
    monkeypatch.setenv("APEX_HUB_TOKEN", "synthetic")
    args = SimpleNamespace(op=OP, track="main", batch=batch)
    submitted = []

    def request(url, headers, data=None):
        assert batch is None and "X-Apex-Batch" not in headers
        assert url == origin + REF_PATH + "?track=main" and data is None
        return dict(
            batch_id="b2", evaluation_round_id=1, problem_version_id=1, revision=1
        )

    monkeypatch.setattr(cli, "request", request)

    def run(args, task, callback):
        assert args.batch == (batch or "b2")
        submitted.append(task)
        callback({"submission_id": "synthetic-web"})
        return 200, {"status": "final"}

    monkeypatch.setattr(cli, "safe_run", run)
    with cli.ThreadingHTTPServer(("127.0.0.1", 0), cli.local_handler(args)) as server:
        monkeypatch.setattr(cli, "BIND", server.server_address)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()

        def post(source, method="POST", **extra):
            connection = http.client.HTTPConnection(*server.server_address, timeout=3)
            body = {
                "track": "main",
                "kind": "first",
                "op_slug": OP,
                "confirm_submit": True,
                "note": "synthetic",
                **extra,
            }
            try:
                connection.request(
                    method,
                    "/submit",
                    cli.encode(body),
                    headers={
                        "Origin": source,
                        "Content-Type": "application/json",
                        "X-Apex-Requested-With": "web",
                    },
                )
                response = connection.getresponse()
                raw = response.read()
                if response.status == 200:
                    assert response.headers["Access-Control-Allow-Origin"] == origin
                    if method == "POST":
                        assert json.loads(raw)["submission_id"] == "synthetic-web"
                return response.status
            finally:
                connection.close()

        try:
            assert post(origin, "OPTIONS") == 200
            assert post("https://different.invalid") == 403
            assert post(origin, op_slug="other") == 400
            assert post(origin, project="/other") == 400
            assert post(origin, batch_id="b2" if batch == "b1" else "b1") == 400
            assert post(origin, batch_id=args.batch, evaluation_round_id=2) == 400
            assert post(origin, batch_id=args.batch, problem_version_id=2) == 400
            assert post(origin, confirm_submit=False) == 400
            if args.batch == "b2":
                assert post(origin) == 400
                assert post(origin, batch_id=args.batch) == 200
            else:
                assert post(origin) == 200
            assert len(submitted) == 1
        finally:
            server.shutdown()
            thread.join()


def test_session_expiry_uses_auth_cookie_only(tmp_path):
    path = tmp_path / "session.json"
    path.write_text(
        json.dumps(
            {
                "user_id": UID,
                "cookies": [
                    {
                        "name": "other",
                        "value": "unused",
                        "expires": time.time() + 86400,
                    },
                    {
                        "name": "cannjudge_auth",
                        "value": "synthetic",
                        "expires": time.time() - 1,
                    },
                ],
            }
        )
    )
    with pytest.raises(cli.Rejected, match="Cookie"):
        cli.cookie_ok(cli.read_identity(path)[1])


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    from app.main import app

    admin_url = os.getenv("APEX_TEST_DB_URL")
    api_url = os.getenv("APEX_TEST_API_DB_URL")
    if not admin_url or not api_url:
        pytest.skip("Use bash tests/integration.sh for an isolated PostgreSQL instance")
    monkeypatch.setenv("APEX_DATABASE_URL", api_url)
    monkeypatch.setenv("HOME", str(tmp_path))
    policy = tmp_path / "policy.json"
    monkeypatch.setenv("APEX_MATERIAL_POLICY_FILE", str(policy))
    engine = create_engine(admin_url)
    with Session(engine) as db, db.begin():
        space, team = create_private_space(db, uuid4().hex, uuid4().hex)
        actor, internal = issue_token(db, space, team, list(SCOPES))
        sender, token = issue_token(db, space, team, list(SCOPES))
        other, second = issue_token(db, space, team, list(SCOPES))
        probe, probe_token = issue_token(db, space, team, list(SCOPES))
    engine.dispose()
    pin = hashlib.sha256(UID.encode()).hexdigest()[:16]
    grants = {
        str(other): {
            "approval_id": str(uuid4()),
            "role": "internal",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        str(probe): {
            "approval_id": str(uuid4()),
            "role": "submitter",
            "expires_at": "2099-01-01T00:00:00Z",
            "submitter": {
                "kind": "probe",
                "label": "synthetic-probe",
                "account_fingerprint": "b" * 16,
            },
        },
        str(actor): {
            "approval_id": str(uuid4()),
            "role": "internal",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        str(sender): {
            "approval_id": str(uuid4()),
            "role": "submitter",
            "expires_at": "2099-01-01T00:00:00Z",
            "submitter": {
                "kind": "main",
                "label": "synthetic",
                "account_fingerprint": pin,
            },
        },
    }
    policy.write_text(
        json.dumps(
            {
                str(space): {
                    "revision": str(uuid4()),
                    "subjects": grants,
                    "judge_channels": {"main": True, "probe": True},
                }
            }
        )
    )
    policy.chmod(0o600)
    monkeypatch.setenv("APEX_EDGE_JUDGE_KIND", "main")
    monkeypatch.setenv("APEX_HUB_URL", "https://synthetic.invalid")
    monkeypatch.setenv("APEX_HUB_TOKEN", internal)
    monkeypatch.setenv("APEX_JUDGE_TOKEN", token)
    with TestClient(app, headers={"Authorization": "Bearer " + internal}) as client:
        response = client.put(REF_PATH, json=REFERENCE)
        assert response.status_code == 200, response.text
        claim = client.post(
            OPS + "/claim", json={"expected_parent_rev": 0, "golden_sha256": None}
        )
        assert claim.status_code == 200, claim.text
        lock_id = claim.json()["lock"]["id"]
        yield client, lock_id, {"Authorization": "Bearer " + second}, probe_token


def test_cli_to_ledger_dress_rehearsal(gateway, tmp_path, monkeypatch, capsys):
    client, lock_id, other, probe_token = gateway
    sent = []
    scores = [32.5, 39.5, 21.0, 39.5, None, 39.5]
    ranking = []

    def request(url, headers, data=None):
        if url.startswith(cli.JUDGE + "/api/"):
            assert "Cookie" in headers and "Authorization" not in headers
            if "/template?" in url:
                return {"data": {"files": TEMPLATE}}
            if url.endswith("/api/submissions/submit"):
                assert data["userId"] == UID
                sent.append(data["files"])
                return {"data": {"submissionId": f"synthetic-{len(sent)}"}}
            if "/ranking?" in url:
                return {"rows": ranking, "pages": 1}
            index = int(url.rsplit("-", 1)[1])
            assert url.endswith(f"/api/submissions/synthetic-{index}")
            return {
                "status": "Pass",
                "score": scores[index - 1],
                "result": [{"time": 14.3}],
            }
        assert url.startswith("https://synthetic.invalid/")
        assert "Cookie" not in headers and "synthetic-cookie" not in json.dumps(data)
        path = url.removeprefix("https://synthetic.invalid")
        response = client.request(
            "GET" if data is None else "POST", path, headers=headers, json=data
        )
        assert response.status_code in (200, 201), response.text
        return response.json()

    monkeypatch.setattr(cli, "request", request)
    project = tmp_path / "project"
    for path, content in FILES.items():
        file = project / path
        file.parent.mkdir(parents=True)
        file.write_bytes(content.encode())
    tests = tmp_path / "tests.json"
    tests.write_text('{"local_passed":true,"sets":4}')
    session = tmp_path / "session.json"
    session.write_text(
        json.dumps(
            {
                "user_id": UID,
                "cookies": [
                    {
                        "name": "cannjudge_auth",
                        "value": "synthetic-cookie",
                        "expires": time.time() + 7200,
                    }
                ],
            }
        )
    )
    args = [
        "--track",
        "main",
        "--op",
        OP,
        "--project",
        str(project),
        "--tests",
        str(tests),
        "--session",
        str(session),
        "--lock-id",
        lock_id,
        "--git-parent",
        "a" * 40,
    ]

    def run_cli(*extra):
        exit_code = cli.main([*args, *extra])
        output = capsys.readouterr()
        assert exit_code == 0, output.out
        return json.loads(output.out)

    def submit(kind, expected="AC"):
        state = client.get(OPS).json()
        parent = ["--expected-parent-rev", str(state["expected_parent_rev"])]
        if state["golden_sha256"]:
            parent += ["--golden-sha256", state["golden_sha256"]]
        result = run_cli(
            "--kind", kind, *parent, "--confirm-submit", "--note", "synthetic rehearsal"
        )
        assert result["result"] == expected
        return result

    def promote(result, golden_sha256=None):
        response = client.post(
            OPS + "/promote",
            json={
                "lock_id": lock_id,
                "expected_parent_rev": result["rev"],
                "golden_sha256": golden_sha256,
            },
        )
        assert response.status_code == 200, response.text

    start = time.monotonic()
    assert run_cli("--dry-run", "--expected-parent-rev", "0")["allowed"]
    assert time.monotonic() - start < 2 and sent == []
    b2 = {"X-Apex-Batch": "b2"}
    assert (
        client.post(
            API + "/batches",
            json={"batch_id": "b2", "mode": "hidden", "name": "第二批"},
        ).status_code
        == 201
    )
    assert (
        client.get(REF_PATH + "?track=main", headers=b2).json()["code"]
        == "NO_REFERENCE"
    )
    assert (
        client.put(
            REF_PATH, headers=b2, json={**REFERENCE, "problem_id": "synthetic-b2"}
        ).status_code
        == 200
    )
    other_lock = client.post(
        OPS + "/claim",
        headers=b2,
        json={"expected_parent_rev": 0, "golden_sha256": None},
    ).json()["lock"]["id"]
    assert run_cli(
        "--batch",
        "b2",
        "--round",
        "1",
        "--problem-version",
        "1",
        "--lock-id",
        other_lock,
        "--dry-run",
        "--expected-parent-rev",
        "0",
    )["allowed"]
    assert sent == []
    first = submit("first")
    promote(first)
    key = next((tmp_path / ".apex-submit").glob("*.json")).stem
    assert run_cli("--resume", key) == first and len(sent) == 1
    (project / SRC).write_text(CODE + "\n// v2")
    second = submit("retest")
    promote(second, first["sha256"])
    (project / SRC).write_text(CODE + "\n// v3")
    bad = submit("retry")
    assert bad["score"] < second["score"]
    assert (
        client.post(
            OPS + "/promote",
            json={
                "lock_id": lock_id,
                "expected_parent_rev": bad["rev"],
                "golden_sha256": second["sha256"],
            },
        ).status_code
        == 409
    )
    restored = submit("restore")
    assert restored["sha256"] == second["sha256"] and sent[-1] == sent[1]
    state = client.get(OPS).json()
    assert (
        state["latest"] == restored
        and state["golden"] == second
        and state["previous_golden"] == first
    )
    usage = client.get(API + "/ledger/quota").json()["main"]
    assert (
        usage["used"] == 4
        and usage["pending"] == 0
        and all(usage[k] == 1 for k in cli.KINDS)
    )
    start = time.monotonic()
    evidence = client.get(API + "/ledger/submissions/synthetic-1/evidence")
    with zipfile.ZipFile(io.BytesIO(evidence.content)) as archive:
        assert archive.read("source/" + SRC).decode() == CODE
        assert json.loads(archive.read("manifest.json"))["git_parent"] == "a" * 40
        assert json.loads(archive.read("receipt.json"))["submissionId"] == "synthetic-1"
        assert json.loads(archive.read("tests.json"))["sets"] == 4
        assert any(
            e["action"] == "source_exported"
            for e in json.loads(archive.read("audit.json"))
        )
    assert time.monotonic() - start < 30
    assert (
        client.get(
            API + "/ledger/submissions/synthetic-1/evidence", headers=other
        ).status_code
        == 403
    )

    # Probe clients see only fingerprints. Even a copied marker cannot cross this gate.
    profile = client.get(REF_PATH + "?track=probe").json()
    assert CODE not in json.dumps(profile)
    with pytest.raises(cli.Rejected, match="35%"):
        preflight(profile=profile, track="probe", shell_sha256=profile["shell_sha256"])
    probe = client.post(
        API + "/facts/probes", json={"op_slug": OP, "hypothesis": "synthetic bucket"}
    ).json()
    body = {
        "op_slug": OP,
        "track": "probe",
        "kind": "first",
        "reservation_id": probe["id"],
        "shell_sha256": profile["shell_sha256"],
        "tests": {"local_passed": True},
        "files": FILES,
        "git_parent": "a" * 40,
        "cookie_expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
    }
    refusal = client.post(API + "/submissions/check", json=body)
    assert refusal.json()["code"] == "SIMILARITY_BLOCKED"
    # This larger candidate would pass a one-way comparison even though its
    # admission would prevent restoring the smaller golden version.
    enlarged = {
        **FILES,
        SRC: SHELL
        + "\n"
        + CODE
        + "\nvoid x() { float s[10]; static_cast<float>(s[0]) * 2; while(true) { s[0]+=4; } }",
    }
    cli.check_similarity(
        cli.fingerprints(enlarged, [SRC]), profile["opposite_references"]
    )
    with pytest.raises(cli.Rejected, match="35%"):
        preflight(
            profile=profile,
            track="probe",
            shell_sha256=profile["shell_sha256"],
            files=enlarged,
        )
    assert (
        client.post(
            API + "/submissions/check", json={**body, "files": enlarged}
        ).json()["code"]
        == "SIMILARITY_BLOCKED"
    )
    (project / ".probe-shell-only").write_text(profile["shell_sha256"])
    assert (
        cli.main(
            [
                "--track",
                "probe",
                "--op",
                OP,
                "--project",
                str(project),
                "--tests",
                str(tests),
                "--session",
                str(session),
                "--git-parent",
                "a" * 40,
                "--reservation-id",
                probe["id"],
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["code"] == "SIMILARITY_BLOCKED"
    assert len(sent) == 4
    audits = client.get(API + "/ledger/audits?action=isolation_blocked").json()["items"]
    assert {row["detail"] for row in audits} == {
        "cli: SIMILARITY_BLOCKED",
        "hub: SIMILARITY_BLOCKED",
    }
    body["files"] = {**FILES, SRC: SHELL}
    assert client.post(API + "/submissions/check", json=body).json()["allowed"]
    # Correct shell and reservation still require the dedicated probe account.
    dispatch = {
        **body,
        "request_id": str(uuid4()),
        "account_fingerprint": "b" * 16,
        "reference_sha256": profile["reference_sha256"],
        "user_id_bytes": 24,
        "confirm_submit": True,
        "note": "approved probe",
    }
    path = API + "/submissions/confirm"
    assert (
        client.post(
            path,
            json=dispatch,
            headers={"X-Apex-Judge-Token": os.environ["APEX_JUDGE_TOKEN"]},
        ).status_code
        == 403
    )
    assert (
        client.post(
            path, json=dispatch, headers={"X-Apex-Judge-Token": probe_token}
        ).status_code
        == 201
    )
    assert (
        client.post(
            path,
            json={**dispatch, "request_id": str(uuid4())},
            headers={"X-Apex-Judge-Token": probe_token},
        ).status_code
        == 409
    )
    assert client.get(OPS).json()["latest"] == restored

    # CANNJudge sometimes returns Pass without a total score. A missing ranking
    # entry cannot block a restore, and a late score cannot undo that restore.
    (project / ".probe-shell-only").unlink()
    (project / SRC).write_text(CODE + "\n// unavailable score")
    unscored = submit("retest", "UNSCORED")
    assert unscored["status"] == "final" and unscored["score"] is None
    assert client.get(OPS).json()["pending"] is None
    assert (
        client.post(
            OPS + "/promote",
            json={
                "lock_id": lock_id,
                "expected_parent_rev": unscored["rev"],
                "golden_sha256": second["sha256"],
            },
        ).json()["code"]
        == "GOLDEN_NOT_ELIGIBLE"
    )
    path = next(
        f
        for f in (tmp_path / ".apex-submit").glob("*.json")
        if json.loads(f.read_bytes()).get("submission_id") == "synthetic-5"
    )
    assert run_cli("--resume", path.stem) == unscored
    final = json.loads(path.read_bytes())["final"]
    omitted = {
        **final,
        "receipt": {k: v for k, v in final["receipt"].items() if k != "score"},
    }
    assert client.post(API + "/submissions/report", json=omitted).json() == unscored
    for changes in (
        {"result": "AC"},
        {"result": "WA"},
        {"result": "UNSCORED", "score": 4},
    ):
        assert (
            client.post(
                API + "/submissions/report", json={**final, **changes}
            ).status_code
            == 409
        )
    restored = submit("restore")
    ranking.append({"submission_id": "synthetic-5", "score": 0})
    scored = run_cli("--resume", path.stem)
    assert scored["result"] == "AC" and scored["score"] == 0
    assert scored["finalized_at"] == unscored["finalized_at"]
    assert run_cli("--resume", path.stem) == scored and len(sent) == 6
    assert client.get(OPS).json()["latest"] == restored
    assert client.get(API + "/ledger/quota").json()["main"]["used"] == 6


def test_submission_authority_and_interrupted_confirmation(gateway):
    client, lock_id, other, _ = gateway
    profile = client.get(REF_PATH + "?track=main").json()
    body = {
        "op_slug": OP,
        "track": "main",
        "kind": "first",
        "lock_id": lock_id,
        "expected_parent_rev": 0,
        "tests": {"local_passed": True},
        "files": FILES,
        "git_parent": "a" * 40,
        "cookie_expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        "reference_sha256": profile["reference_sha256"],
        "request_id": str(uuid4()),
        "confirm_submit": True,
        "note": "synthetic approval",
        "user_id_bytes": len(UID),
        "account_fingerprint": hashlib.sha256(UID.encode()).hexdigest()[:16],
    }
    confirm = API + "/submissions/confirm"
    headers = {"X-Apex-Judge-Token": os.environ["APEX_JUDGE_TOKEN"]}
    admin = create_engine(os.environ["APEX_TEST_DB_URL"])
    with Session(admin) as db, db.begin():
        personal = db.scalar(
            select(AgentCredential).filter_by(
                token_hash=token_digest(os.environ["APEX_JUDGE_TOKEN"])
            )
        )
        owner = User(
            username=uuid4().hex, display_name="submitter", password_hash="synthetic"
        )
        db.add(owner)
        db.flush()
        membership = dict(
            user_id=owner.id, space_id=personal.space_id, team_id=personal.team_id
        )
        db.add(UserMembership(**membership, role="contributor"))
        personal.owner_user_id = owner.id
    assert (
        client.post(confirm, json=body, headers=headers).json()["code"]
        == "SUBMITTER_IDENTITY_MISMATCH"
    )
    with Session(admin) as db, db.begin():
        db.get(UserMembership, membership).role = "maintainer"
    admin.dispose()
    assert (
        client.post(confirm, json=body, headers={**headers, **other}).json()["code"]
        == "WRITE_LOCK_REQUIRED"
    )
    assert client.post(confirm, json=body).status_code == 403
    assert (
        client.post(
            confirm, json={**body, "account_fingerprint": "0" * 16}, headers=headers
        ).status_code
        == 403
    )
    assert (
        client.post(
            confirm, json={**body, "confirm_submit": False}, headers=headers
        ).status_code
        == 403
    )
    assert (
        client.post(
            confirm, json={**body, "reference_sha256": "1" * 64}, headers=headers
        ).status_code
        == 409
    )
    assert client.post(confirm, json=body, headers=headers).status_code == 201
    assert client.post(confirm, json=body, headers=headers).status_code == 409
    path = API + "/submissions/requests/" + body["request_id"]
    assert client.get(path).json()["status"] == "pending"
    assert client.get(path, headers=other).status_code == 404
    stage = API + "/batches/b1/rounds"
    assert (
        client.post(
            stage, headers={"X-Apex-Revision": "1"}, json={"label": "扩点"}
        ).json()["code"]
        == "SUBMISSION_PENDING"
    )
    altered = {
        **REFERENCE,
        "template": [TEMPLATE[0], {**TEMPLATE[1], "content": "revised"}],
    }
    assert client.put(REF_PATH, json=altered).json()["code"] == "NEW_VERSION_REQUIRED"
    b2 = {"X-Apex-Batch": "b2", "X-Apex-Revision": "1"}
    assert (
        client.post(
            API + "/batches",
            json={"batch_id": "b2", "name": "第二批", "mode": "hidden"},
        ).status_code
        == 201
    )
    assert client.get(path, headers=b2).status_code == 404
    assert client.get(API + "/ledger/quota", headers=b2).json()["main"]["used"] == 1
    assert client.put(REF_PATH, headers=b2, json=REFERENCE).status_code == 200
    opposite = client.get(REF_PATH + "?track=probe", headers=b2).json()
    assert opposite["opposite_references"] == [sorted(cli.fingerprints(FILES, [SRC]))]
    new_op = client.post(
        OPS + "/claim",
        headers=b2,
        json={"expected_parent_rev": 0, "golden_sha256": None},
    ).json()
    other_body = {**body, "request_id": str(uuid4()), "lock_id": new_op["lock"]["id"]}
    assert (
        client.post(confirm, headers={**headers, **b2}, json=other_body).json()["code"]
        == "REFERENCE_CHANGED"
    )
    assert (
        client.post(
            OPS + "/release",
            headers=b2,
            json={"lock_id": other_body["lock_id"], "handoff": "换版"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            API + f"/batches/b2/ops/{OP}/versions",
            headers=b2,
            json={"reason": "题意更新"},
        ).status_code
        == 201
    )
    b2["X-Apex-Revision"] = "2"
    assert (
        client.get(REF_PATH + "?track=main", headers=b2).json()["code"]
        == "NO_REFERENCE"
    )
    assert (
        client.put(
            REF_PATH, headers=b2, json={**altered, "problem_id": "next"}
        ).status_code
        == 200
    )
    assert (
        client.get(REF_PATH + "?track=probe", headers=b2).json()["opposite_references"]
        == opposite["opposite_references"]
    )
    assert client.get(REF_PATH + "?track=main").json() == profile
    assert (
        client.post(
            path + "/not-received",
            json={"confirmed_not_received": False, "note": "pending"},
        ).status_code
        == 409
    )
    result = client.post(
        path + "/not-received",
        json={"confirmed_not_received": True, "note": "verified"},
    )
    assert result.json()["result"] == "SUBMIT_ERROR"
    assert client.get(API + "/ledger/quota").json()["main"]["used"] == 0
    assert client.get(OPS).json()["pending"] is None


def test_reference_binds_operator_and_detects_contiguous_blocks(gateway):
    client, lock_id, _, _ = gateway
    assert client.put(REF_PATH + "-alias", json=REFERENCE).status_code == 409
    assert (
        client.put(REF_PATH, json={**REFERENCE, "problem_id": "other"}).status_code
        == 409
    )
    lines = "\n".join(f"x[{i}]=1;" for i in range(25))
    reference = {
        **REFERENCE,
        "public": {SRC: lines},
        "template": [{**TEMPLATE[0], "content": "private-template-draft"}, TEMPLATE[1]],
    }
    assert client.put(REF_PATH, json=reference).status_code == 200
    profile = client.get(REF_PATH + "?track=main").json()
    assert "private-template-draft" not in json.dumps(profile)
    files = {**FILES, SRC: CODE + "\n" + lines + "\n" + PUBLIC}
    cli.check_similarity(cli.fingerprints(files, [SRC]), profile["references"])
    request = {
        "op_slug": OP,
        "track": "main",
        "kind": "first",
        "lock_id": lock_id,
        "expected_parent_rev": 0,
        "tests": {"synthetic": True},
        "files": files,
        "git_parent": "a" * 40,
        "cookie_expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
    }
    blocked = client.post(API + "/submissions/check", json=request)
    assert (
        blocked.json()["code"] == "SIMILARITY_BLOCKED"
        and "25" in blocked.json()["message"]
    )
    request["tests"]["unsafe"] = {"cookies": ["synthetic"]}
    assert client.post(API + "/submissions/check", json=request).status_code == 422
