"""Gemini-style MCP OAuth requests against the real restricted PostgreSQL role."""

import base64
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from material_fixtures import enroll
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_platform_refactor import platform_hub as platform_hub

from app import mcp_oauth
from app.api import mcp_oauth as routes
from app.auth import hash_password, token_digest
from app.main import app
from app.models import AgentCredential, McpOAuthGrant, McpOAuthToken, UserMembership
from app.platform.models import User

ORIGIN = "https://hub.example"
RESOURCE = ORIGIN + "/api/mcp"
CALLBACK = "http://localhost:52964/oauth/callback"
GOOGLE = "https://oauth-redirect.googleusercontent.com/r/demo-app"
BROWSER = {"Origin": ORIGIN, "X-Apex-Requested-With": "web"}
VERIFIER = "abc_123" * 8
PROOF = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
    .decode()
    .rstrip("=")
)


@pytest.fixture(autouse=True)
def isolated_oauth_limits():
    # All TestClient instances share the same peer and process.
    routes._recent_posts.cache_clear()
    yield
    routes._recent_posts.cache_clear()


def test_anonymous_registration_limit(monkeypatch):
    monkeypatch.setenv("APEX_MCP_OAUTH_ISSUER", ORIGIN)
    monkeypatch.setitem(routes._POST_LIMITS, "/oauth/register", 1)
    now = 1.0
    monkeypatch.setattr(routes, "monotonic", lambda: now)
    client = TestClient(app, client=("registration-limit.invalid", 80))

    # Reject oversized bodies before opening a database connection.
    def register_oversize():
        return client.post("/oauth/register", content=b"x" * 16385)

    assert register_oversize().status_code == 413
    blocked = register_oversize()
    assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "60"
    assert client.post("/oauth/token", content=b"x" * 16385).status_code == 413
    now += 60
    assert register_oversize().status_code == 413


def test_discovery(monkeypatch):
    monkeypatch.delenv("APEX_MCP_OAUTH_ISSUER", raising=False)
    c = TestClient(app)
    assert c.get(mcp_oauth.METADATA_PATH).status_code == 404
    assert c.post("/api/mcp").headers["WWW-Authenticate"] == "Bearer"
    monkeypatch.setenv("APEX_MCP_OAUTH_ISSUER", ORIGIN)
    challenge = c.post("/api/mcp", headers={"Host": "unrelated.example"})
    assert challenge.status_code == 401
    assert (
        challenge.headers["WWW-Authenticate"]
        == f'Bearer resource_metadata="{ORIGIN}{mcp_oauth.METADATA_PATH}", scope="mcp"'
    )
    resource = c.get(mcp_oauth.METADATA_PATH).json()
    assert resource == c.get("/.well-known/oauth-protected-resource").json()
    assert resource["resource"] == RESOURCE
    assert resource["authorization_servers"] == [ORIGIN]
    server = c.get("/.well-known/oauth-authorization-server").json()
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["registration_endpoint"] == ORIGIN + "/oauth/register"
    assert server["issuer"] == ORIGIN
    assert c.post("/oauth/register", content=b"x" * 16385).status_code == 413
    for bad in [
        "http://hub.example",
        "https://host/path",
        "https://user@host",
        "http://localhost.example",
    ]:
        monkeypatch.setenv("APEX_MCP_OAUTH_ISSUER", bad)
        with pytest.raises(ValueError):
            mcp_oauth.issuer()


def register(c, redirect=CALLBACK, method="none"):
    response = c.post(
        "/oauth/register",
        json={
            "client_name": "Gemini CLI MCP Client",
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": method,
            "scope": "mcp",
        },
    )
    assert response.status_code == 201, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


@pytest.fixture
def flow(platform_hub, monkeypatch):
    c, admin, identities = platform_hub
    monkeypatch.setenv("APEX_MCP_OAUTH_ISSUER", ORIGIN)
    monkeypatch.delenv("APEX_MCP_OAUTH_GOOGLE_REDIRECTS", raising=False)
    space, team, _, raw = identities[0]
    username = uuid4().hex
    password = uuid4().hex
    with Session(admin) as db, db.begin():
        user = User(
            username=username,
            display_name="MCP synthetic",
            password_hash=hash_password(password),
        )
        db.add(user)
        db.flush()
        uid = user.id
        db.add(
            UserMembership(user_id=uid, space_id=space, team_id=team, role="maintainer")
        )
        agent = db.scalar(
            select(AgentCredential).where(
                AgentCredential.token_hash == token_digest(raw)
            )
        )
        agent.owner_user_id = uid
        agent.label = "test <Agent>"
        aid = agent.id
        other = db.scalar(
            select(AgentCredential).where(
                AgentCredential.token_hash == token_digest(identities[1][3])
            )
        )
        other.owner_user_id = uid
        other_id = other.id
    enroll(space, uid)
    client = register(c)
    assert "client_secret" not in client
    params = {
        "client_id": client["client_id"],
        "redirect_uri": CALLBACK,
        "response_type": "code",
        "resource": RESOURCE,
        "code_challenge": PROOF,
        "code_challenge_method": "S256",
        "scope": "mcp",
        "state": "demo + 123&/=",
    }
    login = c.get("/oauth/authorize", params=params, follow_redirects=False)
    assert login.status_code == 302
    assert login.headers["location"].startswith("/login?next=")
    assert (
        c.post(
            "/api/v1/auth/login", json={"username": username, "password": password}
        ).status_code
        == 200
    )
    return SimpleNamespace(
        c=c,
        admin=admin,
        params=params,
        space=space,
        team=team,
        uid=uid,
        aid=aid,
        other=other_id,
        raw=raw,
    )


def consent(f, *, decision="allow", write=False):
    response = f.c.post(
        "/oauth/authorize",
        params=f.params,
        data={
            "decision": decision,
            "agent_id": str(f.aid),
            "write": "yes" if write else "no",
        },
        headers=BROWSER,
    )
    assert response.status_code == 200, response.text
    redirect = response.json()["redirect_uri"]
    assert redirect.split("?")[0] == f.params["redirect_uri"]
    result = parse_qs(urlsplit(redirect).query)
    assert result["state"] == [f.params["state"]] and result["iss"] == [ORIGIN]
    if decision == "deny":
        assert result["error"] == ["access_denied"] and "code" not in result
        return
    return {
        "grant_type": "authorization_code",
        "code": result["code"][0],
        "client_id": f.params["client_id"],
        "redirect_uri": f.params["redirect_uri"],
        "code_verifier": VERIFIER,
        "resource": RESOURCE,
    }


def exchange(c, form, **kwargs):
    res = c.post("/oauth/token", data=form, **kwargs)
    assert res.status_code == 200, res.text
    assert res.headers["cache-control"] == "no-store"
    result = res.json()
    assert result["token_type"] == "Bearer"
    assert result["expires_in"] == 3600
    assert result["scope"] == "mcp"
    return result


def rpc(c, bearer, method="tools/list", **params):
    return c.post(
        "/api/mcp",
        headers={
            "Authorization": "Bearer " + bearer,
            "Accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )


def test_code_only_consent(flow):
    client = flow.c.post(
        "/oauth/register",
        json={
            "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code"],
            "token_endpoint_auth_method": "none",
        },
    ).json()
    page = flow.c.get(
        "/oauth/authorize", params={**flow.params, "client_id": client["client_id"]}
    )
    assert "60 分钟，无法续期" in page.text and "30 天" not in page.text


def test_consent_and_mcp(flow, monkeypatch):
    def unexpected_maintenance(*args, **kwargs):
        pytest.fail("Read-only OAuth overview performed workflow maintenance")

    for name in ("ensure_default_ops", "reap_expired_leases", "sync_board_for_space"):
        monkeypatch.setattr(f"app.platform.workflow.{name}", unexpected_maintenance)

    f = flow
    c = f.c
    page = c.get("/oauth/authorize", params=f.params)
    assert "test &lt;Agent&gt;" in page.text and str(f.aid) in page.text
    assert str(f.other) not in page.text and f.raw not in page.text
    assert "30 天内续期" in page.text and "自动发布" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    consent(f, decision="deny")
    for headers, agent in [
        ({}, f.aid),
        ({**BROWSER, "Origin": "https://other.example"}, f.aid),
        (BROWSER, f.other),
    ]:
        assert (
            c.post(
                "/oauth/authorize",
                params=f.params,
                headers=headers,
                data={"decision": "allow", "agent_id": str(agent)},
            ).status_code
            == 403
        )
    code = consent(f)
    for changes in [
        {"code_verifier": "z" * 55},
        {"resource": ORIGIN},
        {"redirect_uri": GOOGLE},
        {"client_id": register(c)["client_id"]},
    ]:
        assert c.post("/oauth/token", data={**code, **changes}).status_code == 400
    pair = exchange(c, code)
    access = pair["access_token"]
    assert rpc(c, pair["refresh_token"]).status_code == 401
    assert (
        c.get(
            "/api/v1/workflow/overview", headers={"Authorization": "Bearer " + access}
        ).status_code
        == 401
    )
    initialized = rpc(
        c,
        access,
        "initialize",
        protocolVersion="2025-11-25",
        capabilities={},
        clientInfo={"name": "Gemini CLI", "version": "test"},
    )
    assert initialized.json()["result"]["protocolVersion"] == "2025-11-25"
    assert rpc(c, access).json()["result"]["tools"]
    assert (
        rpc(c, access, "tools/call", name="wf_get_op_overview", arguments={}).json()[
            "result"
        ]["isError"]
        is False
    )
    denied = rpc(c, access, "tools/call", name="wf_claim_task", arguments={}).json()[
        "result"
    ]
    assert denied["isError"] and "proposals:write" in str(denied)
    with Session(f.admin) as db:
        stored = db.get(McpOAuthToken, token_digest(access))
        assert db.get(McpOAuthGrant, stored.grant_id).scopes == ["knowledge:read"]
    with Session(app.state.database_engine) as db:
        assert db.get(McpOAuthToken, token_digest(access)) is None
        assert db.scalar(select(McpOAuthGrant)) is None
    assert c.post("/oauth/token", data=code).json()["error"] == "invalid_grant"
    assert rpc(c, access).status_code == 401
    assert rpc(c, f.raw).status_code == 200


def test_refresh_and_revoke(flow):
    f = flow
    c = f.c
    pair = exchange(c, consent(f, write=True))
    with Session(f.admin) as db:
        stored = db.get(McpOAuthToken, token_digest(pair["access_token"]))
        assert set(db.get(McpOAuthGrant, stored.grant_id).scopes) == {
            "knowledge:read",
            "proposals:write",
        }
    refresh = {
        "grant_type": "refresh_token",
        "refresh_token": pair["refresh_token"],
        "client_id": f.params["client_id"],
    }
    assert (
        c.post("/oauth/token", data={**refresh, "scope": "other"}).json()["error"]
        == "invalid_scope"
    )
    new = exchange(c, refresh)
    assert new["refresh_token"] != pair["refresh_token"]
    assert rpc(c, new["access_token"]).status_code == 200
    assert c.post("/oauth/token", data=refresh).json()["error"] == "invalid_grant"
    assert rpc(c, new["access_token"]).status_code == 401
    pair = exchange(c, consent(f))
    for _ in range(2):
        assert (
            c.post(
                "/oauth/revoke",
                data={
                    "client_id": f.params["client_id"],
                    "token": pair["access_token"],
                },
            ).status_code
            == 200
        )
    assert rpc(c, pair["access_token"]).status_code == 401
    assert (
        c.post(
            "/oauth/token", data={**refresh, "refresh_token": pair["refresh_token"]}
        ).status_code
        == 400
    )


@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
def test_google_registration_and_confidential_client(flow, monkeypatch, method):
    f = flow
    c = f.c
    assert (
        c.post("/oauth/register", json={"redirect_uris": [GOOGLE]}).status_code == 400
    )
    monkeypatch.setenv("APEX_MCP_OAUTH_GOOGLE_REDIRECTS", "1")
    for bad in [
        "https://other.example/callback",
        "http://localhost.example:9000/oauth/callback",
        "http://localhost:70000/oauth/callback",
        CALLBACK + "#fragment",
        "https://oauth-redirect.googleusercontent.com.example/r/demo",
        GOOGLE + "/../elsewhere",
        GOOGLE + "?next=elsewhere",
    ]:
        assert (
            c.post("/oauth/register", json={"redirect_uris": [bad]}).json()["error"]
            == "invalid_redirect_uri"
        )
    client = register(c, GOOGLE, method)
    f.params.update(client_id=client["client_id"], redirect_uri=GOOGLE)
    del f.params["resource"]
    code = consent(f)
    del code["resource"]
    assert c.post("/oauth/token", data=code).status_code == 401
    if method == "client_secret_basic":
        pair = exchange(c, code, auth=(code.pop("client_id"), client["client_secret"]))
    else:
        pair = exchange(c, {**code, "client_secret": client["client_secret"]})
    assert rpc(c, pair["access_token"]).status_code == 200
    monkeypatch.setenv("APEX_MCP_OAUTH_GOOGLE_REDIRECTS", "0")
    assert rpc(c, pair["access_token"]).status_code == 401


def test_pkce_target_and_replay(flow):
    f = flow
    for changes in [
        {"redirect_uri": CALLBACK.replace("52964", "52965")},
        {"client_id": "unregistered"},
    ]:
        res = f.c.get(
            "/oauth/authorize", params={**f.params, **changes}, follow_redirects=False
        )
        assert res.status_code == 400 and "location" not in res.headers
    for key, value, expected in [
        ("scope", "maintainer:write", "invalid_scope"),
        ("resource", ORIGIN, "invalid_target"),
        ("code_challenge_method", "plain", "invalid_request"),
        ("code_challenge", "short", "invalid_request"),
    ]:
        res = f.c.get(
            "/oauth/authorize", params={**f.params, key: value}, follow_redirects=False
        )
        assert res.status_code == 302 and res.headers["location"].startswith(
            CALLBACK + "?"
        )
        assert parse_qs(urlsplit(res.headers["location"]).query)["error"] == [expected]
    code = consent(f)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(lambda _: f.c.post("/oauth/token", data=code), range(2))
        )
    assert sorted(r.status_code for r in responses) == [200, 400]
    code = consent(f)
    with Session(f.admin) as db, db.begin():
        db.get(McpOAuthToken, token_digest(code["code"])).expires_at = datetime.now(
            UTC
        ) - timedelta(minutes=1)
    assert f.c.post("/oauth/token", data=code).json()["error"] == "invalid_grant"


@pytest.mark.parametrize("change", ["agent", "role", "policy", "disabled"])
def test_live_credential_checks(flow, change):
    f = flow
    pair = exchange(f.c, consent(f, write=True))
    with Session(f.admin) as db, db.begin():
        if change == "agent":
            db.get(AgentCredential, f.aid).revoked_at = datetime.now(UTC)
        elif change == "role":
            db.get(UserMembership, (f.uid, f.space, f.team)).role = "reader"
        elif change == "disabled":
            db.get(User, f.uid).disabled_at = datetime.now(UTC)
        else:
            Path(os.environ["APEX_MATERIAL_POLICY_FILE"]).unlink()
    assert rpc(f.c, pair["access_token"]).status_code in (401, 403)
    response = f.c.post(
        "/oauth/token",
        data={
            "client_id": f.params["client_id"],
            "grant_type": "refresh_token",
            "refresh_token": pair["refresh_token"],
        },
    )
    assert response.status_code in (400, 403)


def test_oauth_workspace_and_read_only_lease(flow, monkeypatch):
    f = flow
    meta = f.c.get("/api/v1/auth/me").json()["mcp_oauth"]
    assert meta == {"resource": RESOURCE, "google_redirects": False}
    touches = []
    monkeypatch.setattr(
        "app.mcp_remote.workflow.touch_agent_leases",
        lambda *args, **kwargs: touches.append(kwargs["agent_id"]),
    )
    for write in (False, True):
        access = exchange(f.c, consent(f, write=write))["access_token"]
        with Session(f.admin) as db:
            stored = db.get(McpOAuthToken, token_digest(access))
            grant = db.get(McpOAuthGrant, stored.grant_id)
            assert (grant.space_id, grant.team_id, grant.agent_id, grant.user_id) == (
                f.space,
                f.team,
                f.aid,
                f.uid,
            )
        result = rpc(
            f.c,
            access,
            "tools/call",
            name="wf_query_probes",
            arguments={"op_slug": "demo"},
        )
        assert not result.json()["result"]["isError"]
        assert touches == ([str(f.aid)] if write else [])


def test_access_expiry_and_response_guard(flow):
    from app.auth import credential_guard

    f = flow
    access = exchange(f.c, consent(f))["access_token"]
    digest = token_digest(access)
    engine = app.state.database_engine
    with Session(engine) as db:
        principal = mcp_oauth.resolve_access(db, digest)
    guard = credential_guard(engine, principal, digest, lambda: True)
    assert guard()
    with Session(f.admin) as db, db.begin():
        db.get(McpOAuthToken, digest).expires_at = datetime.now(UTC) - timedelta(
            seconds=5
        )
    assert not guard()
    assert rpc(f.c, access).status_code == 401
