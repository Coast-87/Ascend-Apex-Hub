"""Team invite links, public join flow, quick token onboarding, and team directory."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.api.accounts import USERNAME_RE, _is_secure_request, _session_payload
from app.api.maintainer import Maintainer
from app.auth import (
    SESSION_COOKIE_NAME,
    Principal,
    SessionIdentity,
    get_principal,
    hash_password,
    require_scope,
    token_digest,
)
from app.db import get_session
from app.errors import ApiError
from app.platform.models import TeamInvite

router = APIRouter(prefix="/api/v1", tags=["invites"])
Database = Annotated[Session, Depends(get_session)]
InviteRole = Literal["contributor", "maintainer", "reader"]


def _request_origin(request: Request) -> str:
    proto = (
        request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        or request.url.scheme
        or "http"
    )
    host = (
        request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        or request.headers.get("host", "").strip()
        or request.url.netloc
    )
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


class InviteCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: InviteRole = "contributor"
    max_uses: int = Field(default=10, ge=1, le=1000)
    expires_hours: int = Field(default=168, ge=1, le=24 * 90)


class InviteJoinBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=2, max_length=80)
    display_name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=8, max_length=128)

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


class QuickTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="my-agent", min_length=1, max_length=80)
    days: int = Field(default=30, ge=1, le=30)

    @field_validator("label")
    @classmethod
    def clean_label(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("Token label cannot be empty")
        return clean


@router.post("/invites", status_code=201)
def create_invite(
    body: InviteCreateBody,
    request: Request,
    session: Database,
    principal: Maintainer,
):
    raw_code = "inv_" + secrets.token_urlsafe(24)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=body.expires_hours)
    invite = TeamInvite(
        space_id=principal.space_id,
        team_id=principal.team_id,
        code_hash=token_digest(raw_code),
        role=body.role,
        max_uses=body.max_uses,
        used_count=0,
        expires_at=expires_at,
        created_by=principal.user_id,
    )
    session.add(invite)
    session.flush()
    invite_id = invite.id
    invite_role = invite.role
    invite_max_uses = invite.max_uses
    invite_used_count = invite.used_count
    invite_expires_at = invite.expires_at
    session.commit()
    origin = _request_origin(request)
    return {
        "id": invite_id,
        "code": raw_code,
        "invite_url": f"{origin}/join/{raw_code}",
        "role": invite_role,
        "max_uses": invite_max_uses,
        "used_count": invite_used_count,
        "expires_at": invite_expires_at,
    }


@router.get("/invites")
def list_invites(
    session: Database,
    principal: Maintainer,
):
    now = datetime.now(timezone.utc)
    rows = session.scalars(
        select(TeamInvite)
        .where(
            TeamInvite.space_id == principal.space_id,
            TeamInvite.revoked_at.is_(None),
        )
        .order_by(TeamInvite.created_at.desc(), TeamInvite.id.desc())
    ).all()
    items = [
        {
            "id": row.id,
            "role": row.role,
            "max_uses": row.max_uses,
            "used_count": row.used_count,
            "remaining_uses": max(0, row.max_uses - row.used_count),
            "expires_at": row.expires_at,
            "expired": row.expires_at <= now,
            "created_by": row.created_by,
            "created_at": row.created_at,
        }
        for row in rows
    ]
    return {"items": items}


@router.delete("/invites/{invite_id}")
def revoke_invite(
    invite_id: UUID,
    session: Database,
    principal: Maintainer,
):
    invite = session.scalar(
        select(TeamInvite).where(
            TeamInvite.id == invite_id,
            TeamInvite.space_id == principal.space_id,
        )
    )
    if invite is None:
        raise ApiError(404, "INVITE_NOT_FOUND", "邀请链接不存在")
    if invite.revoked_at is None:
        invite.revoked_at = datetime.now(timezone.utc)
        session.flush()
        revoked_at = invite.revoked_at
        session.commit()
    else:
        revoked_at = invite.revoked_at
    return {
        "id": invite.id,
        "revoked": True,
        "revoked_at": revoked_at,
    }


@router.get("/invites/{code}/preview")
def preview_invite(
    code: str,
    session: Database,
):
    clean_code = code.strip()
    if not clean_code or len(clean_code) > 200:
        raise ApiError(404, "INVITE_INVALID", "邀请链接无效或已过期")
    preview = session.execute(
        text("SELECT hub_preview_invite(:code_hash)"),
        {"code_hash": token_digest(clean_code)},
    ).scalar_one()
    if not preview:
        raise ApiError(404, "INVITE_INVALID", "邀请链接无效、已过期或已达使用上限")
    return {
        "valid": True,
        "team_slug": preview.get("team_slug"),
        "space_slug": preview.get("space_slug"),
        "role": preview.get("role"),
        "expires_at": preview.get("expires_at"),
        "remaining_uses": preview.get("remaining_uses"),
    }


@router.post("/invites/{code}/join", status_code=201)
def join_via_invite(
    code: str,
    body: InviteJoinBody,
    request: Request,
    response: Response,
    session: Database,
):
    clean_code = code.strip()
    if not clean_code or len(clean_code) > 200:
        raise ApiError(404, "INVITE_INVALID", "邀请链接无效或已过期")

    result = session.execute(
        text(
            "SELECT hub_redeem_invite(:code_hash, :username, :display_name, :pw_hash)"
        ),
        {
            "code_hash": token_digest(clean_code),
            "username": body.username,
            "display_name": body.display_name,
            "pw_hash": hash_password(body.password),
        },
    ).scalar_one()
    if not result:
        session.rollback()
        raise ApiError(404, "INVITE_INVALID", "邀请链接无效或已过期")

    error_code = result.get("error")
    if error_code:
        session.rollback()
        if error_code == "USERNAME_TAKEN":
            raise ApiError(409, "USERNAME_TAKEN", "该用户名已被占用，请更换其他用户名")
        if error_code == "INVALID_USERNAME":
            raise ApiError(422, "INVALID_USERNAME", "用户名格式不合法")
        raise ApiError(404, "INVITE_INVALID", "邀请链接无效、已撤销、已过期或已用尽")

    remember_days = 14
    raw_session = "aps_" + secrets.token_urlsafe(32)
    digest = token_digest(raw_session)
    session.execute(
        text("SELECT hub_auth_create_session(:uid, :digest, :days)"),
        {
            "uid": UUID(str(result["user_id"])),
            "digest": digest,
            "days": remember_days,
        },
    )
    resolved = session.execute(
        text("SELECT hub_auth_resolve_session(:digest)"),
        {"digest": digest},
    ).scalar_one()
    session.commit()

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_session,
        max_age=remember_days * 86400,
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


@router.post("/onboarding/quick-token", status_code=201)
def issue_quick_token(
    body: QuickTokenBody,
    session: Database,
    principal: Annotated[Principal, Depends(get_principal)],
):
    scopes = sorted(principal.scopes)
    raw_token = "apx_" + secrets.token_urlsafe(32)
    created = session.execute(
        text(
            "SELECT hub_issue_team_member_v2(:label, :token_hash, :scopes, :days, :owner_id)"
        ),
        {
            "label": body.label,
            "token_hash": token_digest(raw_token),
            "scopes": scopes,
            "days": body.days,
            "owner_id": principal.user_id,
        },
    ).scalar_one()
    session.commit()
    return {
        "id": created.get("id"),
        "label": created.get("label") or body.label,
        "token": raw_token,
        "expires_at": created.get("expires_at"),
        "scopes": created.get("scopes") or scopes,
    }


@router.get("/team/members")
def list_team_directory(
    session: Database,
    principal: Annotated[Principal, Depends(require_scope("knowledge:read"))],
):
    rows = session.execute(text("SELECT hub_list_team_accounts()")).scalar_one() or []
    is_maintainer = "maintainer:write" in principal.scopes
    if is_maintainer:
        items = [
            {
                **row,
                "is_current": str(row.get("user_id")) == str(principal.user_id),
            }
            for row in rows
        ]
    else:
        items = [
            {
                "user_id": row.get("user_id"),
                "username": row.get("username"),
                "display_name": row.get("display_name"),
                "role": row.get("role"),
                "last_login_at": row.get("last_login_at"),
                "created_at": row.get("created_at"),
                "is_current": str(row.get("user_id")) == str(principal.user_id),
            }
            for row in rows
            if row.get("disabled_at") is None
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
    return {
        "items": items,
        "summary": summary,
        "can_manage": is_maintainer,
    }
