import hmac
import os
import re
import secrets
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.admin import _requeue, approve_family, verify_evidence
from app.auth import (
    SCOPES,
    Principal,
    bearer,
    enforce_cookie_csrf,
    require_scope,
    resolve_session_cookie,
    token_digest,
)
from app.db import get_session
from app.errors import ApiError
from app.models import (
    AuditEvent,
    Evidence,
    EvidenceVerification,
    Job,
    Membership,
    Proposal,
    ProposalEvent,
    ProposalEvidence,
    Space,
)
from app.publisher.schemas import MAX_SEQUENCE
from app.publisher.service import (
    PublisherError,
    get_head,
    invalidate_revision,
    load_snapshot,
    publish_entry,
    rollback_snapshot,
)

router = APIRouter(prefix="/api/v1", tags=["maintainer"])
Database = Annotated[Session, Depends(get_session)]


def require_maintainer(
    session: Database,
    principal: Annotated[Principal, Depends(require_scope("maintainer:write"))],
) -> Principal:
    membership = session.get(Membership, (principal.space_id, principal.team_id))
    if membership is None or membership.role != "maintainer":
        raise ApiError(
            403, "FORBIDDEN", "Team membership does not hold the maintainer role"
        )
    return principal


def require_global_admin(
    request: Request,
    session: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    identity = resolve_session_cookie(request, session)
    if identity is not None and identity.is_global_admin:
        enforce_cookie_csrf(request)
        return
    expected = os.environ.get("APEX_GLOBAL_ADMIN_TOKEN", "").strip()
    if not expected:
        raise ApiError(
            503,
            "GLOBAL_ADMIN_DISABLED",
            "Sign in with a global admin account or configure APEX_GLOBAL_ADMIN_TOKEN",
        )
    supplied = credentials.credentials if credentials else ""
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise ApiError(401, "UNAUTHENTICATED", "Invalid global admin token")


Maintainer = Annotated[Principal, Depends(require_maintainer)]


class ReasonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


class ApproveProposalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)
    force: bool = False


class AgentLabelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="", max_length=80)


class InvalidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_id: UUID
    revision: int = Field(gt=0, le=MAX_SEQUENCE)
    reason: str = Field(min_length=1, max_length=1000)


class RollbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_seq: int = Field(gt=0, le=MAX_SEQUENCE)


class MemberCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(min_length=1, max_length=8)
    days: int = Field(default=30, ge=1, le=30)

    @field_validator("label")
    @classmethod
    def clean_label(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("Member label cannot be empty")
        return clean

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, value: list[str]) -> list[str]:
        unique = sorted(set(value))
        if not unique or not set(unique) <= SCOPES:
            raise ValueError("Unsupported scope requested")
        return unique


class MemberUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, max_length=80)
    scopes: list[str] | None = Field(default=None, min_length=1, max_length=8)

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        unique = sorted(set(value))
        if not unique or not set(unique) <= SCOPES:
            raise ValueError("Unsupported scope requested")
        return unique


class MemberRotateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: int = Field(default=30, ge=1, le=30)


class AdminCreateSpaceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space_slug: str = Field(min_length=1, max_length=80)
    team_slug: str = Field(min_length=1, max_length=80)
    label: str = Field(default="团队负责人", min_length=1, max_length=80)
    days: int = Field(default=30, ge=1, le=30)

    @field_validator("space_slug", "team_slug")
    @classmethod
    def validate_slug(cls, value: str) -> str:
        clean = value.strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", clean):
            raise ValueError(
                "Slug must use lowercase letters, digits, or hyphens (1–80 chars)"
            )
        return clean


@router.get("/admin/overview")
def global_overview(
    session: Database,
    _: Annotated[None, Depends(require_global_admin)],
):
    teams = session.execute(text("SELECT hub_global_overview()")).scalar_one()
    return {"teams": teams or []}


@router.post("/admin/spaces", status_code=201)
def admin_create_space(
    body: AdminCreateSpaceBody,
    session: Database,
    _: Annotated[None, Depends(require_global_admin)],
):
    raw_token = "apx_" + secrets.token_urlsafe(32)
    scopes = sorted(SCOPES)
    try:
        created = session.execute(
            text(
                "SELECT hub_admin_create_space_with_token("
                ":space_slug, :team_slug, :label, :token_hash, :scopes, :days)"
            ),
            {
                "space_slug": body.space_slug,
                "team_slug": body.team_slug,
                "label": body.label.strip(),
                "token_hash": token_digest(raw_token),
                "scopes": scopes,
                "days": body.days,
            },
        ).scalar_one()
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ApiError(
            409, "SPACE_ALREADY_EXISTS", "Space slug already exists"
        ) from exc
    return {**created, "token": raw_token}


@router.get("/maintainer/members")
def list_team_members(
    session: Database,
    principal: Maintainer,
):
    raw_items = session.execute(text("SELECT hub_list_team_members()")).scalar_one()
    items = []
    counts = {"total": 0, "active": 0, "expiring_soon": 0, "expired": 0, "revoked": 0}
    for item in raw_items or []:
        status = item.get("status", "active")
        counts["total"] += 1
        if status in counts:
            counts[status] += 1
        items.append(
            {**item, "is_current": str(item.get("id")) == str(principal.agent_id)}
        )
    return {"items": items, "summary": counts, "current_agent_id": principal.agent_id}


@router.post("/maintainer/members", status_code=201)
def issue_team_member(
    body: MemberCreateBody,
    session: Database,
    principal: Maintainer,
):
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


@router.patch("/maintainer/members/{member_id}")
def update_team_member(
    member_id: UUID,
    body: MemberUpdateBody,
    session: Database,
    principal: Maintainer,
):
    if (
        member_id == principal.agent_id
        and body.scopes is not None
        and "maintainer:write" not in body.scopes
    ):
        raise ApiError(
            409,
            "SELF_LOCKOUT_PREVENTED",
            "Cannot remove maintainer:write from your own active credential",
        )
    updated = session.execute(
        text("SELECT hub_update_team_member(:member_id, :label, :scopes)"),
        {"member_id": member_id, "label": body.label, "scopes": body.scopes},
    ).scalar_one()
    if not updated:
        raise ApiError(404, "MEMBER_NOT_FOUND", "Member credential not found in team")
    session.commit()
    return updated


@router.post("/maintainer/members/{member_id}/revoke")
def revoke_team_member(
    member_id: UUID,
    session: Database,
    principal: Maintainer,
):
    if member_id == principal.agent_id:
        raise ApiError(
            409,
            "SELF_REVOKE_PREVENTED",
            "Cannot revoke your own active credential from the dashboard",
        )
    revoked = session.execute(
        text("SELECT hub_revoke_team_member(:member_id)"),
        {"member_id": member_id},
    ).scalar_one()
    if not revoked:
        raise ApiError(404, "MEMBER_NOT_FOUND", "Member credential not found in team")
    session.commit()
    return {"id": member_id, "revoked": True}


@router.post("/maintainer/members/{member_id}/rotate")
def rotate_team_member(
    member_id: UUID,
    body: MemberRotateBody,
    session: Database,
    principal: Maintainer,
):
    if member_id == principal.agent_id:
        raise ApiError(
            409,
            "SELF_ROTATE_PREVENTED",
            "Issue a new maintainer credential first before revoking your current one",
        )
    raw_token = "apx_" + secrets.token_urlsafe(32)
    rotated = session.execute(
        text("SELECT hub_rotate_team_member(:member_id, :token_hash, :days)"),
        {
            "member_id": member_id,
            "token_hash": token_digest(raw_token),
            "days": body.days,
        },
    ).scalar_one()
    if not rotated:
        raise ApiError(404, "MEMBER_NOT_FOUND", "Member credential not found in team")
    session.commit()
    return {**rotated, "token": raw_token}


@router.patch("/maintainer/agents/{agent_id}/label")
def update_agent_label(
    agent_id: UUID,
    body: AgentLabelBody,
    session: Database,
    principal: Maintainer,
):
    clean = body.label.strip() or None
    updated = session.execute(
        text("SELECT hub_set_agent_label(:agent_id, :label)"),
        {"agent_id": agent_id, "label": clean},
    ).scalar_one()
    if not updated:
        raise ApiError(404, "AGENT_NOT_FOUND", "Agent credential not found in team")
    session.commit()
    return {"agent_id": agent_id, "label": clean}


@router.get("/maintainer/evidence")
def list_evidence(
    session: Database,
    principal: Maintainer,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    rows = session.execute(
        select(
            Evidence.id.label("evidence_id"),
            Evidence.actor_id.label("actor_id"),
            Evidence.created_at.label("created_at"),
            Evidence.payload["operator"].as_string().label("operator"),
            Evidence.payload["source_type"].as_string().label("source_type"),
            Evidence.payload["correctness_result"]
            .as_string()
            .label("correctness_result"),
            Evidence.payload["soc"].as_string().label("soc"),
            Evidence.payload["cann"].as_string().label("cann"),
            EvidenceVerification.reason.label("verified_reason"),
            EvidenceVerification.created_at.label("verified_at"),
        )
        .outerjoin(
            EvidenceVerification,
            (EvidenceVerification.space_id == Evidence.space_id)
            & (EvidenceVerification.team_id == Evidence.team_id)
            & (EvidenceVerification.evidence_id == Evidence.id),
        )
        .where(
            Evidence.space_id == principal.space_id,
            Evidence.team_id == principal.team_id,
        )
        .order_by(Evidence.created_at.desc(), Evidence.id.desc())
        .limit(limit)
    ).mappings()
    items = [{**dict(row), "verified": row["verified_at"] is not None} for row in rows]
    return {"items": items}


@router.post("/maintainer/evidence/{evidence_id}/verify")
def verify_evidence_endpoint(
    evidence_id: UUID,
    body: ReasonBody,
    session: Database,
    principal: Maintainer,
):
    try:
        verify_evidence(session, evidence_id, body.reason.strip())
        session.commit()
    except ValueError as exc:
        session.rollback()
        raise ApiError(409, "VERIFICATION_FAILED", str(exc)) from exc
    return {"evidence_id": evidence_id, "verified": True}


@router.post("/maintainer/proposals/{proposal_id}/requeue")
def requeue_proposal_endpoint(
    proposal_id: UUID,
    session: Database,
    principal: Maintainer,
):
    try:
        result = _requeue(session, proposal_id)
        session.commit()
    except ValueError as exc:
        session.rollback()
        raise ApiError(409, "REQUEUE_FAILED", str(exc)) from exc
    return result


def _emit_kb_activity_safe(
    session: Session,
    *,
    space_id: UUID,
    actor_name: str,
    kind: str,
    summary: str,
    severity: str = "info",
    op_slug: str | None = None,
    payload: dict | None = None,
) -> None:
    try:
        from app.platform.events import emit_activity

        with session.begin_nested():
            emit_activity(
                session,
                space_id=space_id,
                op_slug=op_slug,
                actor_name=actor_name,
                kind=kind,
                severity=severity,
                summary=summary,
                payload=payload,
            )
    except Exception:
        pass


@router.post("/maintainer/proposals/{proposal_id}/approve-family")
def approve_family_endpoint(
    proposal_id: UUID,
    body: ReasonBody,
    session: Database,
    principal: Maintainer,
):
    try:
        result = approve_family(
            session,
            proposal_id,
            body.reason.strip(),
            reviewer_team_id=principal.team_id,
        )
        _emit_kb_activity_safe(
            session,
            space_id=principal.space_id,
            actor_name=principal.display_name or principal.username or "维护者",
            kind="kb.family_published",
            severity="success",
            summary=f"已发布算子族规则更新（v{result.get('release_seq', '')}）",
            payload={"proposal_id": str(proposal_id), **result},
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        raise ApiError(409, "FAMILY_APPROVAL_FAILED", str(exc)) from exc
    return result


@router.post("/maintainer/proposals/{proposal_id}/approve")
def approve_proposal_endpoint(
    proposal_id: UUID,
    body: ApproveProposalBody,
    session: Database,
    principal: Maintainer,
):
    from uuid import uuid4

    from app.governance.rules import Action, Decision, assess, claim_fingerprint
    from app.publisher.schemas import ReleaseEntry
    from app.worker import PUBLISHABLE, _authorized_evidence, _release_entry

    reason = body.reason.strip()
    proposal = session.get(Proposal, proposal_id, with_for_update=True)
    if (
        proposal is None
        or proposal.space_id != principal.space_id
        or proposal.team_id != principal.team_id
    ):
        raise ApiError(404, "PROPOSAL_NOT_FOUND", "未找到该提案")
    if proposal.status == "accepted":
        return {
            "proposal_id": proposal.id,
            "status": "accepted",
            "published_release": proposal.published_release,
            "replayed": True,
        }
    if proposal.payload.get("operation") == "propose_family":
        try:
            result = approve_family(
                session,
                proposal_id,
                reason,
                reviewer_team_id=principal.team_id,
            )
            _emit_kb_activity_safe(
                session,
                space_id=principal.space_id,
                actor_name=principal.display_name or principal.username or "维护者",
                kind="kb.family_published",
                severity="success",
                summary=f"已发布算子族规则更新（v{result.get('release_seq', '')}）",
                payload={"proposal_id": str(proposal_id), **result},
            )
            session.commit()
        except ValueError as exc:
            session.rollback()
            raise ApiError(409, "FAMILY_APPROVAL_FAILED", str(exc)) from exc
        return {**result, "status": "accepted"}

    linked_evidence_ids = list(
        session.scalars(
            select(ProposalEvidence.evidence_id).where(
                ProposalEvidence.space_id == principal.space_id,
                ProposalEvidence.team_id == principal.team_id,
                ProposalEvidence.proposal_id == proposal.id,
            )
        )
    )
    verified_count = 0
    for ev_id in linked_evidence_ids:
        if session.get(EvidenceVerification, ev_id) is None:
            verify_evidence(session, ev_id, reason)
            verified_count += 1
    session.flush()

    head = get_head(session, proposal.space_id)
    policy_version = session.scalar(
        select(Space.policy_version).where(Space.id == proposal.space_id)
    )
    snapshot = (
        load_snapshot(session, proposal.space_id, release_seq=head.head_seq)
        if head.head_seq
        else []
    )
    decision = assess(
        {**proposal.payload, "base_head_seq": head.head_seq},
        _authorized_evidence(session, proposal),
        [entry.model_dump(mode="json") for entry in snapshot],
    )
    manual_override = False
    if decision.action not in PUBLISHABLE:
        if not body.force:
            session.commit()
            code = (
                decision.reason_codes[0] if decision.reason_codes else decision.action
            )
            human_msg = {
                "VERIFIED_IN_SCOPE_EVIDENCE_REQUIRED": "自动规则暂未放行：缺少可机审匹配的实测证据。你可以确认后强制放行。",
                "INDEPENDENT_CROSS_PROBLEM_REPLICATION_REQUIRED": "L2 跨题铁律要求 2 题独立实测；可手动强制放行发布。",
                "CONFLICTING_EFFECT": "与知识库已有规则冲突；可先撤销旧条，或手动强制放行。",
                "EVIDENCE_CONTRADICTS_CLAIM": "实测数据与提案结论方向相反；请谨慎核对后再决定是否强制放行。",
                "PROTECTED_ENTRY_MATCH": "命中受保护铁律；需维护者手动确认才可覆盖。",
                "SCOPE_UNKNOWN": "适用范围字段不完整；可手动强制放行。",
            }.get(code, f"自动规则未放行（{code}）；可使用维护者手动强制放行。")
            raise ApiError(409, "APPROVAL_BLOCKED", human_msg)
        manual_override = True
        claim = dict(proposal.payload.get("claim") or {})
        scope = dict(proposal.payload.get("scope") or {})
        if not claim or not scope:
            session.rollback()
            raise ApiError(422, "INVALID_CLAIM", "提案缺少 claim 或 scope，无法发布")
        req_grade = proposal.payload.get("requested_grade", "L1")
        grade = req_grade if req_grade in {"L1", "L2"} else "L1"
        entry = ReleaseEntry(
            entry_id=uuid4(),
            revision=1,
            payload={
                "category": proposal.payload.get("category", "hardware-laws"),
                "claim": claim,
                "scope": scope,
                "boundary": str(proposal.payload.get("boundary") or "").strip()
                or f"由维护者手动批准发布（{reason}）。",
                "source_claim_hash": claim_fingerprint(proposal.payload),
                "evidence_fingerprints": [],
            },
            grade=grade,
            evidence_ids=sorted(linked_evidence_ids),
        )
        decision = Decision(
            Action.CREATE_ENTRY,
            ("MAINTAINER_MANUAL_OVERRIDE",),
            base_head_seq=head.head_seq,
        )
    else:
        entry = _release_entry(session, proposal, decision, snapshot)

    try:
        actual = publish_entry(
            session,
            proposal.space_id,
            expected_head=head.head_seq,
            expected_epoch=head.invalidation_epoch,
            entry=entry,
            policy_version=policy_version,
        )
    except (ValueError, PublisherError) as exc:
        session.rollback()
        raise ApiError(409, "PUBLISH_FAILED", str(exc)) from exc

    job = session.scalar(
        select(Job).where(Job.proposal_id == proposal.id).with_for_update()
    )
    if job is not None and job.status != "completed":
        job.status = "completed"
        job.last_error = None
    proposal.status = "accepted"
    proposal.published_release = actual.release_seq
    session.add(
        ProposalEvent(
            space_id=proposal.space_id,
            team_id=proposal.team_id,
            proposal_id=proposal.id,
            state="accepted",
            reason_code="MAINTAINER_MANUAL_OVERRIDE"
            if manual_override
            else "MAINTAINER_APPROVED",
        )
    )
    session.add(
        AuditEvent(
            space_id=proposal.space_id,
            team_id=proposal.team_id,
            action="proposal.approved",
            entity_id=proposal.id,
            details={
                "reason": reason,
                "published_release": actual.release_seq,
                "verified_evidence_count": verified_count,
                "manual_override": manual_override,
            },
        )
    )
    _emit_kb_activity_safe(
        session,
        space_id=proposal.space_id,
        op_slug=str((proposal.payload.get("scope") or {}).get("operator") or "")[:80]
        or None,
        actor_name=principal.display_name or principal.username or "维护者",
        kind="kb.published",
        severity="success",
        summary=f"维护者已批准发布知识条目（v{actual.release_seq}）",
        payload={
            "proposal_id": str(proposal.id),
            "release_seq": int(actual.release_seq),
            "manual_override": manual_override,
        },
    )
    session.commit()
    return {
        "proposal_id": proposal.id,
        "status": "accepted",
        "published_release": actual.release_seq,
        "verified_evidence_count": verified_count,
        "manual_override": manual_override,
    }


@router.post("/maintainer/proposals/{proposal_id}/reject")
def reject_proposal_endpoint(
    proposal_id: UUID,
    body: ReasonBody,
    session: Database,
    principal: Maintainer,
):
    reason = body.reason.strip()
    proposal = session.get(Proposal, proposal_id, with_for_update=True)
    if (
        proposal is None
        or proposal.space_id != principal.space_id
        or proposal.team_id != principal.team_id
    ):
        raise ApiError(404, "PROPOSAL_NOT_FOUND", "未找到该提案")
    if proposal.status == "accepted":
        raise ApiError(
            409,
            "ALREADY_ACCEPTED",
            "该提案已发布生效，如需下架请前往知识库撤销对应条目",
        )
    job = session.scalar(
        select(Job).where(Job.proposal_id == proposal.id).with_for_update()
    )
    if job is not None and job.status != "completed":
        job.status = "completed"
        job.last_error = None
    proposal.status = "rejected"
    session.add(
        ProposalEvent(
            space_id=proposal.space_id,
            team_id=proposal.team_id,
            proposal_id=proposal.id,
            state="rejected",
            reason_code="MAINTAINER_REJECTED",
        )
    )
    session.add(
        AuditEvent(
            space_id=proposal.space_id,
            team_id=proposal.team_id,
            action="proposal.rejected",
            entity_id=proposal.id,
            details={"reason": reason},
        )
    )
    _emit_kb_activity_safe(
        session,
        space_id=proposal.space_id,
        actor_name=principal.display_name or principal.username or "维护者",
        kind="kb.proposal_rejected",
        severity="info",
        summary=f"维护者已驳回知识提案 {str(proposal.id)[:8]}",
        payload={"proposal_id": str(proposal.id), "reason": reason},
    )
    session.commit()
    return {"proposal_id": proposal.id, "status": "rejected"}


@router.post("/maintainer/invalidations")
def invalidate_endpoint(
    body: InvalidateBody,
    session: Database,
    principal: Maintainer,
):
    try:
        head = get_head(session, principal.space_id)
        result = invalidate_revision(
            session,
            principal.space_id,
            expected_head=head.head_seq,
            entry_id=body.entry_id,
            revision=body.revision,
            reason=body.reason.strip(),
        )
        _emit_kb_activity_safe(
            session,
            space_id=principal.space_id,
            actor_name=principal.display_name or principal.username or "维护者",
            kind="kb.invalidated",
            severity="warn",
            summary=f"已撤销知识条目 {str(body.entry_id)[:8]} rev {body.revision}",
            payload={
                "entry_id": str(body.entry_id),
                "revision": int(body.revision),
                "epoch": int(result.epoch),
            },
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        raise ApiError(409, "INVALIDATION_FAILED", str(exc)) from exc
    return result.model_dump(mode="json")


@router.post("/maintainer/rollback")
def rollback_endpoint(
    body: RollbackBody,
    session: Database,
    principal: Maintainer,
):
    try:
        space = session.get(Space, principal.space_id)
        head = get_head(session, principal.space_id)
        result = rollback_snapshot(
            session,
            principal.space_id,
            expected_head=head.head_seq,
            target_seq=body.target_seq,
            policy_version=space.policy_version,
        )
        _emit_kb_activity_safe(
            session,
            space_id=principal.space_id,
            actor_name=principal.display_name or principal.username or "维护者",
            kind="kb.rolled_back",
            severity="warn",
            summary=f"知识库已回滚至 v{body.target_seq}（新版本 v{result.release_seq}）",
            payload={
                "target_seq": int(body.target_seq),
                "release_seq": int(result.release_seq),
            },
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        raise ApiError(409, "ROLLBACK_FAILED", str(exc)) from exc
    return result.model_dump(mode="json")
