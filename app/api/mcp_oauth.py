"""OAuth discovery, dynamic registration and browser consent for /api/mcp."""

import base64
import hmac
import re
import secrets
from collections import deque
from functools import lru_cache
from html import escape
from string import Template
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from app import mcp_oauth as oauth
from app.auth import enforce_cookie_csrf, resolve_session_cookie, token_digest
from app.db import get_session
from app.models import McpOAuthClient
from app.web import WEB_ROOT, _security_headers

Database = Annotated[Session, Depends(get_session)]
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
METHODS = ["none", "client_secret_post", "client_secret_basic"]
GRANTS = ["authorization_code", "refresh_token"]
CONSENT = Template((WEB_ROOT / "oauth.html").read_text(encoding="utf-8"))


# Bound anonymous writes even on single-worker installations without a
# gateway limiter. Do not trust forwarding headers supplied by the client.
_POST_LIMITS = {"/oauth/register": 30, "/oauth/token": 120}


@lru_cache(maxsize=2048)
def _recent_posts(path: str, peer: str) -> deque[float]:
    return deque()


def _check_limit(request: Request) -> None:
    path = request.scope["route"].path
    limit = _POST_LIMITS.get(path)
    if limit is None:
        return
    recent = _recent_posts(path, request.client.host if request.client else "")
    now = monotonic()
    while recent and recent[0] <= now - 60:
        recent.popleft()
    if len(recent) >= limit:
        raise HTTPException(429, headers={**NO_STORE, "Retry-After": "60"})
    recent.append(now)


async def enabled(request: Request):
    if not oauth.issuer():
        raise HTTPException(404)
    if request.method == "POST":
        _check_limit(request)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 16384:
                raise HTTPException(413)
            body.extend(chunk)
        request.state.oauth_body = bytes(body)


router = APIRouter(tags=["MCP OAuth"], dependencies=[Depends(enabled)])


def _error(code: str, status: int = 400):
    headers = dict(NO_STORE)
    if status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="MCP OAuth"'
    return JSONResponse({"error": code}, status_code=status, headers=headers)


@router.get("/.well-known/oauth-protected-resource")
@router.get(oauth.METADATA_PATH)
def resource_metadata():
    origin = oauth.issuer()
    return {
        "resource": origin + oauth.RESOURCE_PATH,
        "authorization_servers": [origin],
        "scopes_supported": ["mcp"],
        "bearer_methods_supported": ["header"],
        "resource_name": "Ascend Apex Hub",
    }


@router.get("/.well-known/oauth-authorization-server")
def server_metadata():
    origin = oauth.issuer()
    return {
        "issuer": origin,
        "authorization_endpoint": origin + "/oauth/authorize",
        "registration_endpoint": origin + "/oauth/register",
        "token_endpoint": origin + "/oauth/token",
        "revocation_endpoint": origin + "/oauth/revoke",
        "authorization_response_iss_parameter_supported": True,
        "response_types_supported": ["code"],
        "grant_types_supported": GRANTS,
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": ["mcp"],
        "token_endpoint_auth_methods_supported": METHODS,
        "revocation_endpoint_auth_methods_supported": METHODS,
    }


class Registration(BaseModel):
    client_name: str = Field(default="MCP Client", min_length=1, max_length=100)
    redirect_uris: list[str] = Field(min_length=1, max_length=12)
    grant_types: list[Literal["authorization_code", "refresh_token"]] = GRANTS
    response_types: list[Literal["code"]] = ["code"]
    token_endpoint_auth_method: Literal[
        "none", "client_secret_post", "client_secret_basic"
    ] = "client_secret_basic"
    scope: Literal["", "mcp"] = "mcp"


@router.post("/oauth/register", status_code=201)
def register(request: Request, db: Database):
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "application/json"
    ):
        return _error("invalid_client_metadata")
    try:
        data = Registration.model_validate_json(request.state.oauth_body)
    except ValidationError:
        return _error("invalid_client_metadata")
    if (
        "authorization_code" not in data.grant_types
        or data.response_types != ["code"]
        or not data.client_name.isprintable()
    ):
        return _error("invalid_client_metadata")
    if not all(oauth.allowed_redirect(uri) for uri in data.redirect_uris):
        return _error("invalid_redirect_uri")
    secret = (
        secrets.token_urlsafe(32) if data.token_endpoint_auth_method != "none" else None
    )
    client = McpOAuthClient(
        id=secrets.token_urlsafe(24),
        name=data.client_name,
        redirect_uris=data.redirect_uris,
        auth_method=data.token_endpoint_auth_method,
        secret_hash=token_digest(secret) if secret else None,
        allow_refresh="refresh_token" in data.grant_types,
    )
    oauth.bind_client(db, client.id)
    db.add(client)
    db.commit()
    result = {
        **data.model_dump(),
        "scope": "mcp",
        "client_id": client.id,
        "client_id_issued_at": int(client.created_at.timestamp()),
    }
    if secret:
        result.update(client_secret=secret, client_secret_expires_at=0)
    return JSONResponse(result, status_code=201, headers=NO_STORE)


def _client(db: Session, client_id: str) -> McpOAuthClient | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}", client_id):
        return None
    oauth.bind_client(db, client_id)
    return db.get(McpOAuthClient, client_id)


def _valid_target(params) -> bool:
    resource = oauth.issuer() + oauth.RESOURCE_PATH
    return params.get("resource", resource) in (resource, resource + "/")


def _callback(params, **response):
    if "state" in params:
        response["state"] = params["state"]
    return params["redirect_uri"] + "?" + urlencode({**response, "iss": oauth.issuer()})


def _form(request: Request) -> dict[str, str] | None:
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "application/x-www-form-urlencoded"
    ):
        return None
    try:
        fields = parse_qsl(
            request.state.oauth_body.decode(),
            keep_blank_values=True,
            max_num_fields=32,
            errors="strict",
        )
    except ValueError:
        return None
    values = dict(fields)
    return values if len(values) == len(fields) else None


@router.get("/oauth/authorize")
@router.post("/oauth/authorize")
def authorize(request: Request, db: Database):
    params = request.query_params
    if len(params.multi_items()) != len(params) or len(request.url.query) > 8192:
        return _error("invalid_request")
    client = _client(db, params.get("client_id", ""))
    uri = params.get("redirect_uri", "")
    if not client or uri not in client.redirect_uris or not oauth.allowed_redirect(uri):
        return _error("invalid_request")

    error = None
    if params.get("response_type") != "code":
        error = "unsupported_response_type"
    elif params.get("code_challenge_method") != "S256" or not re.fullmatch(
        r"[A-Za-z0-9_-]{43}", params.get("code_challenge", "")
    ):
        error = "invalid_request"
    elif params.get("scope", "mcp") != "mcp":
        error = "invalid_scope"
    elif not _valid_target(params):
        error = "invalid_target"
    if error:
        return RedirectResponse(_callback(params, error=error), 302, headers=NO_STORE)

    identity = resolve_session_cookie(request, db)
    if request.method == "GET":
        if not identity:
            login = "/login?" + urlencode(
                {"next": "/oauth/authorize?" + request.url.query}
            )
            return RedirectResponse(login, 302, headers=_security_headers())
        choices = []
        for agent in oauth.agents(db, identity.raw_token_hash):
            writable = "yes" if oauth.WRITE in agent.scopes else "no"
            label = escape(agent.display_name or "Agent")
            choices.append(
                f'<option value="{agent.agent_id}" data-write="{writable}">'
                f"{label} · {str(agent.agent_id)[:8]}</option>"
            )
        workspace = next(
            (
                w["team_slug"]
                for w in identity.workspaces
                if str(w["team_id"]) == str(identity.active_team_id)
            ),
            "未加入战队",
        )
        page = CONSENT.substitute(
            client=escape(client.name),
            lifetime=(
                f"客户端最长可在 {oauth.GRANT_LIFETIME.days} 天内续期"
                if client.allow_refresh
                else f"本次访问最长 {oauth.ACCESS_LIFETIME // 60} 分钟，无法续期"
            ),
            redirect=escape(uri),
            username=escape(identity.username),
            workspace=escape(workspace),
            options="".join(choices),
            unavailable="hidden" if choices else "",
            available="" if choices else "hidden",
        )
        return HTMLResponse(page, headers=_security_headers())

    enforce_cookie_csrf(request)
    if not identity or request.headers.get("origin") != oauth.issuer():
        return _error("access_denied", 403)
    form = _form(request)
    if not form or form.get("decision") not in {"allow", "deny"}:
        return _error("invalid_request")
    if form["decision"] == "deny":
        target = _callback(params, error="access_denied")
    else:
        agent = next(
            (
                a
                for a in oauth.agents(db, identity.raw_token_hash)
                if str(a.agent_id) == form.get("agent_id")
            ),
            None,
        )
        if (
            not agent
            or agent.user_id != identity.user_id
            or agent.space_id != identity.active_space_id
            or agent.team_id != identity.active_team_id
        ):
            return _error("access_denied", 403)
        code = oauth.authorize(
            db, client, agent, uri, params["code_challenge"], form.get("write") == "yes"
        )
        target = _callback(params, code=code)
    # The same-origin consent page navigates the browser. Never fetch a callback
    # here or send the user's Hub credentials to a client.
    return JSONResponse({"redirect_uri": target}, headers=NO_STORE)


def _authenticate(request: Request, db: Database, form: dict[str, str]):
    client_id = form.get("client_id", "")
    secret = form.get("client_secret")
    method = "client_secret_post" if secret is not None else "none"
    header = request.headers.get("authorization")
    if header is not None:
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "basic" or secret is not None:
            return None
        try:
            basic_id, secret = (
                base64.b64decode(value, validate=True).decode("ascii").split(":", 1)
            )
        except ValueError:
            return None
        if client_id and client_id != basic_id:
            return None
        client_id, method = basic_id, "client_secret_basic"
    client = _client(db, client_id)
    if not client or client.auth_method != method:
        return None
    if client.secret_hash and not hmac.compare_digest(
        client.secret_hash, token_digest(secret or "")
    ):
        return None
    return client


@router.post("/oauth/token")
def token(request: Request, db: Database):
    form = _form(request)
    if not form:
        return _error("invalid_request")
    client = _authenticate(request, db, form)
    if not client:
        return _error("invalid_client", 401)
    if not _valid_target(form):
        return _error("invalid_target")
    if form.get("grant_type") not in GRANTS or (
        form["grant_type"] == "refresh_token" and not client.allow_refresh
    ):
        return _error("unsupported_grant_type")
    if form.get("scope", "mcp") != "mcp":
        return _error("invalid_scope")
    result = oauth.exchange(db, client, form)
    if not result:
        return _error("invalid_grant")
    return JSONResponse(result.model_dump(exclude_none=True), headers=NO_STORE)


@router.post("/oauth/revoke")
def revoke(request: Request, db: Database):
    form = _form(request)
    if not form or not form.get("token"):
        return _error("invalid_request")
    client = _authenticate(request, db, form)
    if not client:
        return _error("invalid_client", 401)
    oauth.revoke(db, client, form["token"])
    return JSONResponse({}, headers=NO_STORE)
