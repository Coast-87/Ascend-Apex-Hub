from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import Principal, require_scope
from app.db import get_session
from app.errors import ApiError, request_id
from app.intake import add_batch, add_evidence, add_proposal, get_proposal
from app.models import Job, Proposal, ProposalEvent, Space, Team
from app.schemas import BatchInput, CandidateInput, EvidenceInput

router = APIRouter(prefix="/api/v1", tags=["intake"])
Database = Annotated[Session, Depends(get_session)]
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]
Contributor = Annotated[Principal, Depends(require_scope("proposals:write"))]
EvidenceContributor = Annotated[Principal, Depends(require_scope("evidence:write"))]
IdempotencyHeader = Annotated[
    str | None, Header(alias="Idempotency-Key", max_length=160)
]
ProposalState = Literal[
    "pending", "reviewing", "accepted", "rejected", "disputed", "needs_evidence"
]


def _validate_key(header: str | None, key: str) -> None:
    if header is not None and header != key:
        raise ApiError(
            422, "SCHEMA_INVALID", "The idempotency header must match the request body"
        )


@router.post("/proposals", status_code=201)
@router.post("/conflicts", status_code=201)
@router.post("/promotion-requests", status_code=201)
@router.post("/families", status_code=201)
def propose(
    body: CandidateInput,
    request: Request,
    response: Response,
    session: Database,
    principal: Contributor,
    key: IdempotencyHeader = None,
):
    _validate_key(key, body.idempotency_key)
    required_operation = {
        "conflicts": "report_conflict",
        "promotion-requests": "request_promotion",
        "families": "propose_family",
    }.get(request.url.path.rsplit("/", 1)[-1])
    if required_operation is not None and body.operation != required_operation:
        raise ApiError(
            422, "SCHEMA_INVALID", "Proposal operation does not match the endpoint"
        )
    proposal_id, replayed = add_proposal(session, principal, body, request_id(request))
    session.commit()
    if replayed:
        response.status_code = 200
    return {
        "proposal_id": proposal_id,
        "status": "server_received",
        "replayed": replayed,
    }


@router.post("/evidence", status_code=201)
def receive_evidence(
    body: EvidenceInput,
    request: Request,
    response: Response,
    session: Database,
    principal: EvidenceContributor,
    key: IdempotencyHeader = None,
):
    _validate_key(key, body.idempotency_key)
    evidence_id, replayed = add_evidence(session, principal, body, request_id(request))
    session.commit()
    if replayed:
        response.status_code = 200
    return {
        "evidence_id": evidence_id,
        "status": "server_received",
        "replayed": replayed,
    }


@router.post("/distillation-batches", status_code=201)
def distill(
    body: BatchInput,
    request: Request,
    response: Response,
    session: Database,
    principal: Contributor,
    key: IdempotencyHeader = None,
):
    _validate_key(key, body.idempotency_key)
    batch_id, proposal_ids, replayed = add_batch(
        session, principal, body, request_id(request)
    )
    session.commit()
    if replayed:
        response.status_code = 200
    return {
        "batch_id": batch_id,
        "status": "server_received",
        "proposal_ids": proposal_ids,
        "replayed": replayed,
    }


@router.get("/proposals/{proposal_id}")
def proposal_status(proposal_id: UUID, session: Database, principal: Reader):
    proposal = get_proposal(session, principal, proposal_id)
    latest_reason = session.scalar(
        select(ProposalEvent.reason_code)
        .where(
            ProposalEvent.space_id == principal.space_id,
            ProposalEvent.team_id == principal.team_id,
            ProposalEvent.proposal_id == proposal.id,
        )
        .order_by(ProposalEvent.created_at.desc(), ProposalEvent.id.desc())
        .limit(1)
    )
    return {
        "proposal_id": proposal.id,
        "status": proposal.status,
        "created_at": proposal.created_at,
        "reason_code": latest_reason,
        "published_release": proposal.published_release,
    }


@router.get("/proposals")
def recent_proposals(
    session: Database,
    principal: Reader,
    status: ProposalState | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 12,
):
    latest_reason = (
        select(ProposalEvent.reason_code)
        .where(
            ProposalEvent.space_id == Proposal.space_id,
            ProposalEvent.team_id == Proposal.team_id,
            ProposalEvent.proposal_id == Proposal.id,
        )
        .order_by(ProposalEvent.created_at.desc(), ProposalEvent.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    title = func.left(
        func.coalesce(
            Proposal.payload["claim"]["statement"].as_string(),
            Proposal.payload["family"]["display_name"].as_string(),
        ),
        180,
    )
    query = select(
        Proposal.id.label("proposal_id"),
        Proposal.actor_id.label("actor_id"),
        Proposal.status,
        Proposal.created_at,
        Proposal.published_release,
        Proposal.payload["operation"].as_string().label("operation"),
        Proposal.payload["claim"]["subject"].as_string().label("subject"),
        title.label("title"),
        latest_reason.label("reason_code"),
    ).where(
        Proposal.space_id == principal.space_id, Proposal.team_id == principal.team_id
    )
    if status is not None:
        query = query.where(Proposal.status == status)
    rows = session.execute(
        query.order_by(Proposal.created_at.desc(), Proposal.id.desc()).limit(limit)
    ).mappings()
    return {"items": [dict(row) for row in rows]}


@router.get("/status")
def hub_status(session: Database, principal: Reader):
    from app.publisher.service import get_head

    head = get_head(session, principal.space_id)
    queue = {
        job_status: count
        for job_status, count in session.execute(
            select(Job.status, func.count())
            .where(Job.space_id == principal.space_id, Job.team_id == principal.team_id)
            .group_by(Job.status)
        )
    }
    return {
        "space_id": principal.space_id,
        "space_slug": session.scalar(
            select(Space.slug).where(Space.id == principal.space_id)
        ),
        "team_id": principal.team_id,
        "team_slug": session.scalar(
            select(Team.slug).where(Team.id == principal.team_id)
        ),
        "head_seq": head.head_seq,
        "invalidation_epoch": head.invalidation_epoch,
        "can_maintain": "maintainer:write" in principal.scopes,
        "queue": queue,
    }
