import hmac
import secrets
import time
from dataclasses import dataclass
from hashlib import scrypt, sha256
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db import get_session
from app.errors import ApiError
from app.models import AgentCredential

SCOPES = frozenset(
    {
        "knowledge:read",
        "proposals:write",
        "evidence:write",
        "verification:claim",
        "maintainer:write",
    }
)
ROLE_SCOPES: dict[str, frozenset[str]] = {
    "reader": frozenset({"knowledge:read"}),
    "contributor": frozenset(
        {"knowledge:read", "proposals:write", "evidence:write", "verification:claim"}
    ),
    "maintainer": SCOPES,
}
SESSION_COOKIE_NAME = "apex_session"
_CSRF_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
bearer = HTTPBearer(auto_error=False)
_TOUCH_CACHE: dict[tuple[str, str], float] = {}


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded[:64]
    if request.client and request.client.host:
        return str(request.client.host)[:64]
    return ""


def _record_touch(
    request: Request, kind: str, target_id: UUID, endpoint: str = ""
) -> None:
    now = time.monotonic()
    key = (kind, str(target_id))
    ttl = 3.0 if kind == "token" else 15.0
    if now - _TOUCH_CACHE.get(key, 0.0) < ttl:
        return
    if len(_TOUCH_CACHE) > 2048:
        _TOUCH_CACHE.clear()
    _TOUCH_CACHE[key] = now
    state = getattr(getattr(request, "app", None), "state", None)
    db_engine = getattr(state, "database_engine", None)
    if db_engine is None:
        return
    ip = _client_ip(request)
    ua = (request.headers.get("user-agent") or "")[:200]
    try:
        with db_engine.begin() as conn:
            if kind == "token":
                conn.execute(
                    text("SELECT hub_touch_agent_connection(:cid, :ip, :ua, :ep)"),
                    {"cid": target_id, "ip": ip, "ua": ua, "ep": endpoint[:120]},
                )
            else:
                conn.execute(
                    text("SELECT hub_touch_session_connection(:sid, :ip, :ua)"),
                    {"sid": target_id, "ip": ip, "ua": ua},
                )
    except Exception:
        pass


@dataclass(frozen=True)
class Principal:
    agent_id: UUID
    space_id: UUID
    team_id: UUID
    scopes: frozenset[str]
    user_id: UUID | None = None
    username: str | None = None
    display_name: str | None = None
    is_global_admin: bool = False
    auth_method: str = "token"
    probe_binding: str | None = None
    probe_until: int = 0


@dataclass(frozen=True)
class SessionIdentity:
    session_id: UUID
    user_id: UUID
    username: str
    display_name: str
    is_global_admin: bool
    active_space_id: UUID | None
    active_team_id: UUID | None
    active_role: str | None
    workspaces: tuple[dict, ...]
    raw_token_hash: str


def token_digest(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 16384, 8, 1
    derived = scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${derived.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n_s, r_s, p_s, salt_hex, dk_hex = encoded.split("$")
        if scheme != "scrypt":
            return False
        derived = scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(bytes.fromhex(dk_hex)),
        )
        return hmac.compare_digest(derived.hex(), dk_hex)
    except (ValueError, TypeError):
        return False


def enforce_cookie_csrf(request: Request) -> None:
    if request.method.upper() in _CSRF_METHODS:
        if request.headers.get("X-Apex-Requested-With") != "web":
            raise ApiError(
                403,
                "CSRF_HEADER_REQUIRED",
                "Missing X-Apex-Requested-With header for cookie-authenticated write",
            )


def resolve_session_cookie(
    request: Request, session: Session
) -> SessionIdentity | None:
    raw = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not raw.startswith("aps_") or not 40 <= len(raw) <= 128 or not raw.isascii():
        return None
    digest = token_digest(raw)
    data = session.execute(
        text("SELECT hub_auth_resolve_session(:digest)"), {"digest": digest}
    ).scalar_one()
    if not data:
        return None
    identity = SessionIdentity(
        session_id=UUID(str(data["session_id"])),
        user_id=UUID(str(data["user_id"])),
        username=str(data["username"]),
        display_name=str(data["display_name"]),
        is_global_admin=bool(data.get("is_global_admin")),
        active_space_id=(
            UUID(str(data["active_space_id"])) if data.get("active_space_id") else None
        ),
        active_team_id=(
            UUID(str(data["active_team_id"])) if data.get("active_team_id") else None
        ),
        active_role=str(data["active_role"]) if data.get("active_role") else None,
        workspaces=tuple(data.get("workspaces") or []),
        raw_token_hash=digest,
    )
    # Cookies are shared across tabs, including for non-material actions
    # such as creating an invitation or issuing a personal token.
    expected = request.headers.get("X-Apex-Workspace")
    if expected and expected != (
        f"{identity.user_id}/{identity.active_space_id}/{identity.active_team_id}"
    ):
        raise ApiError(403, "SESSION_CHANGED", "登录身份或战队已变化，请重新加载页面")
    return identity


def require_session_user(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
) -> SessionIdentity:
    identity = resolve_session_cookie(request, session)
    if identity is None:
        raise ApiError(401, "UNAUTHENTICATED", "Sign in with an account session first")
    enforce_cookie_csrf(request)
    return identity


def get_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    session: Annotated[Session, Depends(get_session)],
) -> Principal:
    from app.platform import probe_sessions
    from app.platform.material_policy import SUBMITTER_ENDPOINTS, response_guard

    endpoint = request.scope.get("endpoint")
    ticket = None
    if credentials and credentials.credentials.startswith(probe_sessions.PREFIX):
        # A local probe session can never authenticate as its parent on other APIs.
        name = getattr(endpoint, "__name__", "")
        if (
            getattr(endpoint, "__module__", "") != "app.api.platform_routes"
            or name not in SUBMITTER_ENDPOINTS
        ):
            raise ApiError(403, "PROBE_SESSION_SCOPE", "探针会话仅限本地提测端")
        ticket = probe_sessions.decode(credentials.credentials)
        if ticket.receipt_only and name != "judge_report_submission":
            raise ApiError(403, "PROBE_RECEIPT_ONLY", "对账会话仅允许回报在途任务")
    principal = _authenticated(request, credentials, session, ticket=ticket)
    private = getattr(endpoint, "__module__", "") in {
        "app.api.command_center_routes",
        "app.api.commander_routes",
        "app.api.council_routes",
        "app.api.dashboard_routes",
        "app.api.platform_routes",
    }
    guard = response_guard(
        principal,
        getattr(endpoint, "__name__", ""),
        "private" if private else "rest",
        request.scope["state"],
    )
    if ticket:
        # Bind the in-transaction check to the very same policy snapshot as the
        # response guard. A response-time denial alone cannot undo a commit.
        session.info["judge_policy_guard"] = guard
    if private:
        raw = (
            credentials.credentials
            if credentials
            else request.cookies.get(SESSION_COOKIE_NAME, "")
        )
        request.state.material_guard = credential_guard(
            request.app.state.database_engine,
            principal,
            ticket.parent_digest if ticket else token_digest(raw),
            guard,
        )
    return principal


def credential_guard(engine, principal, digest, check_policy):
    """Re-resolve the original identity in a fresh transaction for sensitive responses."""

    def allowed():
        if not check_policy():
            return False
        try:
            with Session(engine) as db:
                if principal.auth_method == "oauth":
                    from app.mcp_oauth import resolve_access

                    valid = resolve_access(db, digest) == principal
                elif principal.auth_method in {"token", "probe_session"}:
                    db.execute(
                        text("SELECT set_config('apex.token_hash',:digest,true)"),
                        {"digest": digest},
                    )
                    cred = db.scalar(
                        select(AgentCredential).where(
                            AgentCredential.id == principal.agent_id,
                            AgentCredential.token_hash == digest,
                            AgentCredential.revoked_at.is_(None),
                            AgentCredential.expires_at > func.now(),
                        )
                    )
                    valid = bool(
                        cred
                        and cred.owner_user_id == principal.user_id
                        and cred.space_id == principal.space_id
                        and cred.team_id == principal.team_id
                        and (
                            ("proposals:write" in cred.scopes)
                            if principal.auth_method == "probe_session"
                            else frozenset(cred.scopes) == principal.scopes
                        )
                    )
                else:
                    data = db.execute(
                        text("SELECT hub_auth_resolve_session(:digest)"),
                        {"digest": digest},
                    ).scalar_one()
                    valid = bool(
                        data
                        and str(data["user_id"]) == str(principal.user_id)
                        and str(data["active_space_id"]) == str(principal.space_id)
                        and str(data["active_team_id"]) == str(principal.team_id)
                        and ROLE_SCOPES.get(data["active_role"]) == principal.scopes
                    )
        except Exception:
            valid = False
        if not valid:
            from app.platform.material_policy import audit

            audit(
                principal.space_id,
                "response",
                "IDENTITY_CHANGED",
                actor=principal.agent_id,
            )
        # A grant can expire or be revoked while waiting for the database.
        return valid and check_policy()

    return allowed


def _authenticated(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    session: Annotated[Session, Depends(get_session)],
    *,
    ticket=None,
) -> Principal:
    error = ApiError(401, "UNAUTHENTICATED", "A valid agent credential is required")
    token = credentials.credentials if credentials else ""

    if token:
        if not ticket and (
            not token.startswith("apx_")
            or not 40 <= len(token) <= 128
            or not token.isascii()
        ):
            raise error
        digest = ticket.parent_digest if ticket else token_digest(token)
        session.execute(
            text("SELECT set_config('apex.token_hash', :digest, true)"),
            {"digest": digest},
        )
        credential = session.scalar(
            select(AgentCredential).where(
                AgentCredential.token_hash == digest,
                AgentCredential.revoked_at.is_(None),
                AgentCredential.expires_at > func.now(),
            )
        )
        if credential is None or (
            ticket and "proposals:write" not in credential.scopes
        ):
            raise error
        _record_touch(
            request,
            "token",
            credential.id,
            f"{request.method.upper()} {request.url.path}",
        )
        session.execute(
            text(
                "SELECT set_config('apex.space_id', :space, true), "
                "set_config('apex.team_id', :team, true)"
            ),
            {"space": str(credential.space_id), "team": str(credential.team_id)},
        )
        return Principal(
            credential.id,
            credential.space_id,
            credential.team_id,
            frozenset({"proposals:write"}) if ticket else frozenset(credential.scopes),
            user_id=credential.owner_user_id,
            display_name=credential.label,
            auth_method="probe_session" if ticket else "token",
            probe_binding=ticket.binding if ticket else None,
            probe_until=ticket.expires if ticket else 0,
        )

    identity = resolve_session_cookie(request, session)
    if identity is None:
        raise error
    _record_touch(request, "web", identity.session_id)
    enforce_cookie_csrf(request)
    if (
        identity.active_space_id is None
        or identity.active_team_id is None
        or identity.active_role not in ROLE_SCOPES
    ):
        raise ApiError(
            403,
            "NO_WORKSPACE_ASSIGNED",
            "This user account is not assigned to an active team workspace",
        )
    session.execute(
        text(
            "SELECT set_config('apex.space_id', :space, true), "
            "set_config('apex.team_id', :team, true)"
        ),
        {
            "space": str(identity.active_space_id),
            "team": str(identity.active_team_id),
        },
    )
    return Principal(
        agent_id=identity.user_id,
        space_id=identity.active_space_id,
        team_id=identity.active_team_id,
        scopes=ROLE_SCOPES[identity.active_role],
        user_id=identity.user_id,
        username=identity.username,
        display_name=identity.display_name,
        is_global_admin=identity.is_global_admin,
        auth_method="session",
    )


def require_scope(scope: str):
    def require(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
        if scope not in principal.scopes:
            raise ApiError(403, "FORBIDDEN", "The credential lacks the required scope")
        return principal

    return require
