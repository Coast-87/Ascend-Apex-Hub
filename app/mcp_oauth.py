"""OAuth grants for the remote MCP resource only. Never mint or expose an apx_ key."""

import base64
import hmac
import os
import re
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from mcp.shared.auth import OAuthToken
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.auth import ROLE_SCOPES, Principal, token_digest
from app.errors import ApiError
from app.models import McpOAuthClient, McpOAuthGrant, McpOAuthToken
from app.platform import material_policy

ACCESS_PREFIX = "apoa_"
RESOURCE_PATH = "/api/mcp"
METADATA_PATH = "/.well-known/oauth-protected-resource" + RESOURCE_PATH
READ = "knowledge:read"
WRITE = "proposals:write"
ACCESS_LIFETIME = 3600
GRANT_LIFETIME = timedelta(days=30)
CODE_LIFETIME = timedelta(minutes=2)


def issuer() -> str:
    """Only deployment configuration can determine the public origin."""
    origin = os.getenv("APEX_MCP_OAUTH_ISSUER", "").strip().removesuffix("/")
    if not origin:
        return ""
    if re.fullmatch(r"https?://(?:[a-zA-Z0-9.-]+|\[::1\])(?::[0-9]{1,5})?", origin):
        url = urlsplit(origin)
        if (
            (url.port is None or url.port > 0)
            and (
                url.scheme == "https"
                or url.hostname in {"localhost", "127.0.0.1", "::1"}
            )
            and len(origin) <= 480
        ):
            return origin
    raise ValueError(
        "APEX_MCP_OAUTH_ISSUER must be an HTTPS origin or loopback HTTP origin"
    )


def challenge(invalid: bool = False) -> str:
    origin = issuer()
    if not origin:
        return "Bearer"
    value = f'Bearer resource_metadata="{origin}{METADATA_PATH}", scope="mcp"'
    return value + (', error="invalid_token"' if invalid else "")


def google_redirects_enabled() -> bool:
    return os.getenv("APEX_MCP_OAUTH_GOOGLE_REDIRECTS") == "1"


def allowed_redirect(uri: str) -> bool:
    # CLI ports are assigned before DCR. The full registered URI must match later.
    loopback = re.fullmatch(
        r"http://(?:localhost|127\.0\.0\.1|\[::1\]):([1-9][0-9]{0,4})/(?:oauth/)?callback",
        uri,
    )
    if loopback:
        return int(loopback[1]) <= 65535
    if not google_redirects_enabled():
        return False
    return uri == "https://antigravity.google/oauth-callback" or bool(
        re.fullmatch(
            r"https://oauth-redirect(?:-sandbox|-test)?\.googleusercontent\.com/[ar]/[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,255}",
            uri,
        )
    )


def bind_client(db: Session, client_id: str) -> None:
    db.execute(
        text("SELECT set_config('apex.oauth_client', :id, true)"), {"id": client_id}
    )


def _bind_grant(db: Session, grant_id: UUID) -> None:
    db.execute(
        text("SELECT set_config('apex.oauth_grant', :id, true)"), {"id": str(grant_id)}
    )


def agents(db: Session, session_hash: str | None = None) -> list[Principal]:
    """A browser session and its delegated agent each need independent H10 approval."""
    rows = db.execute(
        text("SELECT * FROM hub_mcp_oauth_agents(:session_hash)"),
        {"session_hash": session_hash},
    )
    approved = []
    policies = {}
    for row in rows:
        scopes = ROLE_SCOPES[row.member_role].intersection(row.scopes, {READ, WRITE})
        if READ not in scopes:
            continue
        agent = Principal(
            row.agent_id,
            row.space_id,
            row.team_id,
            scopes,
            user_id=row.user_id,
            display_name=row.label,
            auth_method="oauth",
        )
        user = replace(agent, agent_id=row.user_id, auth_method="session")
        if agent.space_id not in policies:
            policies[agent.space_id] = material_policy.policy(agent.space_id)
        rules = policies[agent.space_id]
        try:
            for subject in (user, agent):
                material_policy.authorize(subject, "mcp", channel="mcp", rules=rules)
        except ApiError:
            if session_hash is None:
                raise
            continue
        approved.append(agent)
    return approved


def _mint(db: Session, grant: McpOAuthGrant, kind: str, expires: datetime) -> str:
    prefix = {"access": ACCESS_PREFIX, "refresh": "apor_", "code": "apoc_"}[kind]
    raw = prefix + secrets.token_urlsafe(32)
    db.add(
        McpOAuthToken(
            digest=token_digest(raw),
            grant_id=grant.id,
            kind=kind,
            expires_at=expires,
        )
    )
    return raw


def authorize(
    db: Session,
    client: McpOAuthClient,
    agent: Principal,
    redirect_uri: str,
    code_challenge: str,
    write: bool,
) -> str:
    now = datetime.now(UTC)
    grant = McpOAuthGrant(
        id=uuid4(),
        client_id=client.id,
        space_id=agent.space_id,
        team_id=agent.team_id,
        agent_id=agent.agent_id,
        user_id=agent.user_id,
        scopes=[READ, WRITE] if write and WRITE in agent.scopes else [READ],
        resource=issuer() + RESOURCE_PATH,
        redirect_uri=redirect_uri,
        challenge=code_challenge,
        expires_at=now + GRANT_LIFETIME,
    )
    _bind_grant(db, grant.id)
    db.add(grant)
    db.flush()
    code = _mint(db, grant, "code", now + CODE_LIFETIME)
    db.commit()
    return code


def _lookup(db: Session, digest: str, *, lock: bool):
    db.execute(
        text("SELECT set_config('apex.oauth_digest', :digest, true)"),
        {"digest": digest},
    )
    stmt = (
        select(McpOAuthToken, McpOAuthGrant)
        .join(McpOAuthGrant, McpOAuthGrant.id == McpOAuthToken.grant_id)
        .where(
            McpOAuthToken.digest == digest,
            McpOAuthGrant.revoked_at.is_(None),
            McpOAuthGrant.resource == issuer() + RESOURCE_PATH,
        )
    )
    if lock:
        stmt = stmt.with_for_update()
    return db.execute(stmt).one_or_none()


def _subject(db: Session, grant: McpOAuthGrant) -> Principal | None:
    for agent in agents(db):
        if (
            agent.agent_id == grant.agent_id
            and agent.user_id == grant.user_id
            and agent.scopes.issuperset(grant.scopes)
        ):
            return replace(agent, scopes=frozenset(grant.scopes))
    return None


def resolve_access(db: Session, digest: str) -> Principal | None:
    if not issuer():
        return None
    pair = _lookup(db, digest, lock=False)
    if not pair:
        return None
    token, grant = pair
    if token.kind != "access" or not allowed_redirect(grant.redirect_uri):
        return None
    # The SQL identity lookup also checks grant and token lifetime, current
    # membership, account status, agent ownership, revocation and expiry.
    return _subject(db, grant)


def exchange(
    db: Session, client: McpOAuthClient, data: dict[str, str]
) -> OAuthToken | None:
    is_code = data["grant_type"] == "authorization_code"
    raw = data.get("code" if is_code else "refresh_token", "")
    pair = _lookup(db, token_digest(raw), lock=True)
    if not pair:
        return None
    token, grant = pair
    now = datetime.now(UTC)
    if (
        grant.client_id != client.id
        or not allowed_redirect(grant.redirect_uri)
        or token.kind != ("code" if is_code else "refresh")
        or token.expires_at <= now
        or grant.expires_at <= now
    ):
        return None
    if is_code:
        verifier = data.get("code_verifier", "")
        if not re.fullmatch(r"[a-zA-Z0-9._~-]{43,128}", verifier):
            return None
        proof = (
            base64.urlsafe_b64encode(sha256(verifier.encode("ascii")).digest())
            .decode("ascii")
            .rstrip("=")
        )
        if grant.redirect_uri != data.get("redirect_uri") or not hmac.compare_digest(
            proof, grant.challenge
        ):
            return None
    _bind_grant(db, grant.id)
    if token.consumed_at is not None:
        # RFC 9700: a previously used refresh token compromises the entire grant.
        grant.revoked_at = now
        db.commit()
        return None
    try:
        subject = _subject(db, grant)
    except ApiError:
        return None
    if not subject:
        return None
    token.consumed_at = now
    lifetime = min(ACCESS_LIFETIME, int((grant.expires_at - now).total_seconds()))
    if lifetime < 1:
        return None
    result = OAuthToken(
        access_token=_mint(db, grant, "access", now + timedelta(seconds=lifetime)),
        refresh_token=_mint(db, grant, "refresh", grant.expires_at)
        if client.allow_refresh
        else None,
        expires_in=lifetime,
        scope="mcp",
    )
    db.commit()
    return result


def revoke(db: Session, client: McpOAuthClient, raw: str) -> None:
    pair = _lookup(db, token_digest(raw), lock=True)
    if pair:
        token, grant = pair
        if client.id == grant.client_id and token.kind in ("access", "refresh"):
            _bind_grant(db, grant.id)
            grant.revoked_at = datetime.now(UTC)
            db.commit()
