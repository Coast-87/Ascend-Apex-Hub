"""Account sign-in, HTTP session lifecycle, team user management, and self-service API tokens."""

import re
import secrets
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import mcp_oauth
from app.api.maintainer import Maintainer
from app.auth import (
    SCOPES,
    SESSION_COOKIE_NAME,
    Principal,
    SessionIdentity,
    enforce_cookie_csrf,
    get_principal,
    hash_password,
    require_session_user,
    resolve_session_cookie,
    token_digest,
    verify_password,
)
from app.db import get_session
from app.errors import ApiError

router = APIRouter(prefix="/api/v1", tags=["accounts"])
Database = Annotated[Session, Depends(get_session)]
MemberRole = Literal["reader", "contributor", "maintainer"]
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._@-]{1,79}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")


def _is_secure_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=2, max_length=80)
    password: str = Field(min_length=1, max_length=128)
    remember_days: int = Field(default=14, ge=1, le=30)


class SwitchWorkspaceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space_id: UUID
    team_id: UUID


class ChangePasswordBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class ProfileUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=80)

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("Display name cannot be empty")
        return clean


class AccountCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=2, max_length=80)
    display_name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=8, max_length=128)
    role: MemberRole = "contributor"

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        clean = value.strip().lower()
        if not USERNAME_RE.fullmatch(clean):
            raise ValueError(
                "Username/email must be 2–80 chars of lowercase letters, digits, or . _ @ -"
            )
        return clean

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("Display name cannot be empty")
        return clean


class AccountUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    role: MemberRole | None = None
    disabled: bool | None = None
    new_password: str | None = Field(default=None, min_length=8, max_length=128)


class SelfTokenCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(min_length=1, max_length=8)
    days: int = Field(default=30, ge=1, le=30)

    @field_validator("label")
    @classmethod
    def clean_label(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("Token label cannot be empty")
        return clean

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, value: list[str]) -> list[str]:
        unique = sorted(set(value))
        if not unique or not set(unique) <= SCOPES:
            raise ValueError("Unsupported scope requested")
        return unique


class AdminSessionSpaceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space_slug: str = Field(min_length=1, max_length=80)
    team_slug: str = Field(min_length=1, max_length=80)

    @field_validator("space_slug", "team_slug")
    @classmethod
    def validate_slug(cls, value: str) -> str:
        clean = value.strip().lower()
        if not SLUG_RE.fullmatch(clean):
            raise ValueError("Slug must use lowercase letters, digits, or hyphens")
        return clean


def _session_payload(identity: SessionIdentity) -> dict:
    active_ws = next(
        (
            w
            for w in identity.workspaces
            if str(w.get("space_id")) == str(identity.active_space_id)
            and str(w.get("team_id")) == str(identity.active_team_id)
        ),
        None,
    )
    return {
        "authenticated": True,
        "user": {
            "user_id": identity.user_id,
            "username": identity.username,
            "display_name": identity.display_name,
            "is_global_admin": identity.is_global_admin,
        },
        "active_workspace": active_ws,
        "workspaces": list(identity.workspaces),
    }


@router.post("/auth/login")
def login(
    body: LoginBody,
    request: Request,
    response: Response,
    session: Database,
):
    user = session.execute(
        text("SELECT hub_auth_get_user(:username)"),
        {"username": body.username.strip().lower()},
    ).scalar_one()
    if (
        not user
        or user.get("disabled_at") is not None
        or not verify_password(body.password, str(user.get("password_hash") or ""))
    ):
        raise ApiError(401, "INVALID_CREDENTIALS", "用户名或密码错误，或账号已停用")

    raw_session = "aps_" + secrets.token_urlsafe(32)
    digest = token_digest(raw_session)
    session.execute(
        text("SELECT hub_auth_create_session(:uid, :digest, :days)"),
        {"uid": UUID(str(user["id"])), "digest": digest, "days": body.remember_days},
    )
    resolved = session.execute(
        text("SELECT hub_auth_resolve_session(:digest)"), {"digest": digest}
    ).scalar_one()
    session.commit()

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_session,
        max_age=body.remember_days * 86400,
        httponly=True,
        samesite="lax",
        secure=_is_secure_request(request),
        path="/",
    )
    identity = SessionIdentity(
        session_id=UUID(str(resolved["session_id"])),
        user_id=UUID(str(resolved["user_id"])),
        username=str(resolved["username"]),
        display_name=str(resolved["display_name"]),
        is_global_admin=bool(resolved.get("is_global_admin")),
        active_space_id=(
            UUID(str(resolved["active_space_id"]))
            if resolved.get("active_space_id")
            else None
        ),
        active_team_id=(
            UUID(str(resolved["active_team_id"]))
            if resolved.get("active_team_id")
            else None
        ),
        active_role=(
            str(resolved["active_role"]) if resolved.get("active_role") else None
        ),
        workspaces=tuple(resolved.get("workspaces") or []),
        raw_token_hash=digest,
    )
    return _session_payload(identity)


@router.post("/auth/logout")
def logout(request: Request, response: Response, session: Database):
    enforce_cookie_csrf(request)
    raw = request.cookies.get(SESSION_COOKIE_NAME, "")
    if raw.startswith("aps_"):
        session.execute(
            text("SELECT hub_auth_revoke_session(:digest)"),
            {"digest": token_digest(raw)},
        )
        session.commit()
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"authenticated": False}


@router.get("/auth/me")
def current_user(request: Request, response: Response, session: Database):
    response.headers["Cache-Control"] = "no-store"
    identity = resolve_session_cookie(request, session)
    if identity is None:
        return {"authenticated": False, "user": None, "workspaces": []}
    payload = _session_payload(identity)
    if origin := mcp_oauth.issuer():
        payload["mcp_oauth"] = {
            "resource": origin + mcp_oauth.RESOURCE_PATH,
            "google_redirects": mcp_oauth.google_redirects_enabled(),
        }
    return payload


@router.post("/auth/switch-workspace")
def switch_workspace(
    body: SwitchWorkspaceBody,
    session: Database,
    identity: Annotated[SessionIdentity, Depends(require_session_user)],
):
    switched = session.execute(
        text("SELECT hub_auth_switch_workspace(:digest, :space_id, :team_id)"),
        {
            "digest": identity.raw_token_hash,
            "space_id": body.space_id,
            "team_id": body.team_id,
        },
    ).scalar_one()
    if not switched:
        raise ApiError(403, "WORKSPACE_FORBIDDEN", "当前账号未加入目标团队空间")
    session.commit()
    return {"switched": True, "space_id": body.space_id, "team_id": body.team_id}


@router.post("/auth/change-password")
def change_password(
    body: ChangePasswordBody,
    session: Database,
    identity: Annotated[SessionIdentity, Depends(require_session_user)],
):
    user = session.execute(
        text("SELECT hub_auth_get_user_by_id(:uid)"), {"uid": identity.user_id}
    ).scalar_one()
    if not user or not verify_password(
        body.current_password, str(user.get("password_hash") or "")
    ):
        raise ApiError(400, "INVALID_CURRENT_PASSWORD", "当前密码不正确")
    updated = session.execute(
        text("SELECT hub_auth_change_password(:uid, :new_hash)"),
        {"uid": identity.user_id, "new_hash": hash_password(body.new_password)},
    ).scalar_one()
    if not updated:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", "当前登录账号不存在或已停用")
    session.commit()
    return {"updated": True}


@router.patch("/auth/profile")
def update_profile(
    body: ProfileUpdateBody,
    session: Database,
    identity: Annotated[SessionIdentity, Depends(require_session_user)],
):
    updated = session.execute(
        text("SELECT hub_auth_update_profile(:uid, :display_name)"),
        {"uid": identity.user_id, "display_name": body.display_name},
    ).scalar_one()
    if not updated:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", "当前登录账号不存在或已停用")
    session.commit()
    return {"updated": True, "user": updated}


@router.get("/accounts")
def list_team_accounts(session: Database, principal: Maintainer):
    rows = session.execute(text("SELECT hub_list_team_accounts()")).scalar_one() or []
    items = [
        {**row, "is_current": str(row.get("user_id")) == str(principal.user_id)}
        for row in rows
    ]
    summary = {
        "total": len(items),
        "active": sum(1 for item in items if item.get("disabled_at") is None),
        "maintainers": sum(
            1
            for item in items
            if item.get("disabled_at") is None and item.get("role") == "maintainer"
        ),
        "disabled": sum(1 for item in items if item.get("disabled_at") is not None),
    }
    return {"items": items, "summary": summary}


@router.post("/accounts", status_code=201)
def create_team_account(
    body: AccountCreateBody,
    session: Database,
    principal: Maintainer,
):
    try:
        created = session.execute(
            text(
                "SELECT hub_create_team_account(:username, :display_name, :pw_hash, :role)"
            ),
            {
                "username": body.username,
                "display_name": body.display_name,
                "pw_hash": hash_password(body.password),
                "role": body.role,
            },
        ).scalar_one()
        from app.platform.events import emit_activity

        role_zh = {"maintainer": "队长", "contributor": "队员", "reader": "只读"}.get(
            body.role, body.role
        )
        emit_activity(
            session,
            space_id=principal.space_id,
            actor_name=principal.display_name or principal.username or "队长",
            kind="member.added",
            severity="success",
            summary=f"已添加成员 {body.display_name}（{body.username} · {role_zh}）",
            payload={"username": body.username, "role": body.role},
        )
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ApiError(
            409, "MEMBER_ALREADY_IN_TEAM", "该账号已在当前团队空间中"
        ) from exc
    return created


@router.patch("/accounts/{user_id}")
def update_team_account(
    user_id: UUID,
    body: AccountUpdateBody,
    session: Database,
    principal: Maintainer,
):
    if principal.user_id is not None and user_id == principal.user_id:
        if body.disabled is True:
            raise ApiError(409, "SELF_DISABLE_PREVENTED", "不能停用自己当前登录的账号")
        if body.role is not None and body.role != "maintainer":
            raise ApiError(
                409, "SELF_DEMOTE_PREVENTED", "不能降级自己当前账号的维护者角色"
            )
    new_hash = hash_password(body.new_password) if body.new_password else None
    updated = session.execute(
        text(
            "SELECT hub_update_team_account(:uid, :dname, :role, :disabled, :new_hash)"
        ),
        {
            "uid": user_id,
            "dname": body.display_name,
            "role": body.role,
            "disabled": body.disabled,
            "new_hash": new_hash,
        },
    ).scalar_one()
    if not updated:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", "当前团队中未找到该成员账号")
    session.commit()
    return updated


@router.delete("/accounts/{user_id}")
def remove_team_account(
    user_id: UUID,
    session: Database,
    principal: Maintainer,
):
    if principal.user_id is not None and user_id == principal.user_id:
        raise ApiError(409, "SELF_REMOVE_PREVENTED", "不能将自己移出当前战队")
    removed = session.execute(
        text("SELECT hub_remove_team_account(:uid)"),
        {"uid": user_id},
    ).scalar_one()
    if not removed:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", "当前战队中未找到该成员账号")
    if isinstance(removed, dict) and removed.get("error") == "LAST_MAINTAINER":
        raise ApiError(409, "LAST_MAINTAINER_PREVENTED", "战队至少需要保留一名队长")
    from app.platform.events import emit_activity

    dname = removed.get("display_name") or removed.get("username") or str(user_id)[:8]
    emit_activity(
        session,
        space_id=principal.space_id,
        actor_name=principal.display_name or principal.username or "队长",
        kind="member.removed",
        severity="warn",
        summary=f"已将成员 {dname} 移出战队并吊销本队凭证",
        payload={"user_id": str(user_id), "username": removed.get("username")},
    )
    session.commit()
    return removed


@router.post("/my-tokens", status_code=201)
def issue_own_api_token(
    body: SelfTokenCreateBody,
    session: Database,
    principal: Annotated[Principal, Depends(get_principal)],
):
    if not set(body.scopes) <= principal.scopes:
        raise ApiError(
            403,
            "SCOPE_EXCEEDS_ROLE",
            "签发的 API Token 权限不能超出当前账号在团队中的角色范围",
        )
    raw_token = "apx_" + secrets.token_urlsafe(32)
    created = session.execute(
        text(
            "SELECT hub_issue_team_member_v2(:label, :token_hash, :scopes, :days, :owner_id)"
        ),
        {
            "label": body.label,
            "token_hash": token_digest(raw_token),
            "scopes": body.scopes,
            "days": body.days,
            "owner_id": principal.user_id,
        },
    ).scalar_one()
    session.commit()
    return {**created, "token": raw_token}


@router.post("/admin/spaces-session", status_code=201)
def admin_create_space_via_session(
    body: AdminSessionSpaceBody,
    session: Database,
    identity: Annotated[SessionIdentity, Depends(require_session_user)],
):
    if not identity.is_global_admin:
        raise ApiError(403, "FORBIDDEN", "仅全局站长账号可创建新团队私有空间")
    try:
        created = session.execute(
            text(
                "SELECT hub_admin_create_space_for_user(:space_slug, :team_slug, :uid)"
            ),
            {
                "space_slug": body.space_slug,
                "team_slug": body.team_slug,
                "uid": identity.user_id,
            },
        ).scalar_one()
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ApiError(409, "SPACE_ALREADY_EXISTS", "该空间标识已存在") from exc
    return created
