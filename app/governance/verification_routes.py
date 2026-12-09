from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import Field
from sqlalchemy.orm import Session

from app.auth import Principal, require_scope
from app.db import get_session
from app.errors import request_id
from app.governance.verification import (
    VerificationTask,
    claim_task,
    list_tasks,
    submit_result,
)
from app.schemas import ProtocolModel, Tag

router = APIRouter(prefix="/api/v1/verification-tasks", tags=["verification"])
Database = Annotated[Session, Depends(get_session)]
Verifier = Annotated[Principal, Depends(require_scope("verification:claim"))]


class VerificationProfile(ProtocolModel):
    soc: Tag
    arch: Tag
    cann: Tag
    operator: Tag
    dtype: Tag
    family: Tag | None = None
    layout: Tag | None = None
    format: Tag | None = None
    total_bytes: Annotated[int, Field(ge=0, le=2**53)] | None = None
    shape: (
        Annotated[
            list[Annotated[int, Field(ge=1, le=2**31 - 1)]],
            Field(min_length=1, max_length=12),
        ]
        | None
    ) = None


class VerifyTaskQuery(VerificationProfile):
    limit: Annotated[int, Field(ge=1, le=50)] = 20


class ClaimVerificationInput(ProtocolModel):
    profile: VerificationProfile
    resources_available: Literal[True]
    available_seconds: Annotated[int, Field(ge=1, le=86400)]


class SubmitVerificationInput(ProtocolModel):
    lease_token: UUID
    outcome: Literal["passed", "failed", "insufficient_signal"]
    summary: Annotated[str, Field(min_length=1, max_length=1000)]
    evidence_ids: Annotated[list[UUID], Field(min_length=1, max_length=32)]


def _spec(task: VerificationTask) -> dict:
    return {
        "id": task.id,
        "proposal_id": task.proposal_id,
        "spec": task.spec,
        "budget_seconds": task.budget_seconds,
    }


@router.get("")
def verification_tasks(
    profile: Annotated[VerifyTaskQuery, Query()], session: Database, principal: Verifier
):
    tasks = list_tasks(
        session,
        principal,
        profile.model_dump(mode="json", exclude={"limit"}, exclude_none=True),
        limit=profile.limit,
    )
    return {"items": [_spec(task) for task in tasks]}


@router.post("/{task_id}/claim")
def claim_verification(
    task_id: UUID,
    body: ClaimVerificationInput,
    request: Request,
    session: Database,
    principal: Verifier,
):
    task = claim_task(
        session,
        principal,
        task_id,
        body.profile.model_dump(mode="json", exclude_none=True),
        available_seconds=body.available_seconds,
        request_id=request_id(request),
    )
    result = {
        **_spec(task),
        "lease_token": task.lease_token,
        "lease_until": task.lease_until,
    }
    session.commit()
    return result


@router.post("/{task_id}/results", status_code=201)
def submit_verification(
    task_id: UUID,
    body: SubmitVerificationInput,
    request: Request,
    response: Response,
    session: Database,
    principal: Verifier,
):
    result, replayed = submit_result(
        session,
        principal,
        task_id,
        body.lease_token,
        outcome=body.outcome,
        summary=body.summary,
        evidence_ids=body.evidence_ids,
        request_id=request_id(request),
    )
    receipt = {
        "result_id": result.id,
        "outcome": result.outcome,
        "status": "server_received",
        "replayed": replayed,
    }
    session.commit()
    if replayed:
        response.status_code = 200
    return receipt
