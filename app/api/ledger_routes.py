"""HTTP surface for the team ledger. Submissions enter via the submission gate only."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.maintainer import Maintainer
from app.auth import Principal, require_scope, set_team_context
from app.db import get_session
from app.errors import ApiError
from app.platform import ledger

router = APIRouter(prefix="/api/v1/ledger", tags=["ledger"])
Database = Annotated[Session, Depends(get_session)]
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]
Contributor = Annotated[Principal, Depends(require_scope("proposals:write"))]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Parent(Closed):
    expected_parent_rev: int = Field(ge=0, strict=True)
    golden_sha256: str | None = Field(pattern=r"^[a-f0-9]{64}$")


class Lock(Closed):
    lock_id: UUID


class Promotion(Parent, Lock):
    pass


class Release(Lock):
    handoff: str = Field(min_length=1, max_length=2000)


class Policy(Closed):
    lock_minutes: int = Field(ge=30, le=180, strict=True)
    daily_main: int = Field(ge=0, le=100000, strict=True)
    daily_probe: int = Field(ge=0, le=100000, strict=True)
    recovery_reserve: int = Field(ge=0, le=100000, strict=True)
    cutoff_locked: StrictBool


class Grant(Closed):
    user_id: UUID
    allowed: StrictBool
    problem_version_id: int | None = Field(default=None, ge=1, strict=True)


def _write(session, principal, operation, body, **kwargs):
    result = operation(session, principal, **kwargs, **body.model_dump())
    session.commit()
    return result


@router.get("/ops")
def operators(session: Database, principal: Reader):
    return {"items": ledger.list_ops(session, principal)}


@router.get("/ops/{op_slug}")
def overview(
    op_slug: str,
    session: Database,
    principal: Reader,
    problem_version_id: int | None = Query(None, ge=1),
):
    return ledger.overview(session, principal, op_slug, problem_version_id)


@router.post("/ops/{op_slug}/claim")
def claim(op_slug: str, body: Parent, session: Database, principal: Contributor):
    return _write(session, principal, ledger.claim, body, op_slug=op_slug)


@router.post("/ops/{op_slug}/heartbeat")
def heartbeat(op_slug: str, body: Lock, session: Database, principal: Contributor):
    return _write(session, principal, ledger.heartbeat, body, op_slug=op_slug)


@router.post("/ops/{op_slug}/release")
def release(op_slug: str, body: Release, session: Database, principal: Contributor):
    return _write(session, principal, ledger.release, body, op_slug=op_slug)


@router.post("/ops/{op_slug}/promote")
def promote(op_slug: str, body: Promotion, session: Database, principal: Contributor):
    return _write(session, principal, ledger.promote, body, op_slug=op_slug)


@router.get("/policy")
def policy(session: Database, principal: Reader):
    return ledger.policy(session, principal)


@router.put("/policy")
def save_policy(body: Policy, session: Database, principal: Maintainer):
    return _write(session, principal, ledger.update_policy, body)


@router.get("/quota")
def quota(session: Database, principal: Reader):
    return ledger.quota(session, principal)


@router.get("/submissions")
def submissions(
    session: Database,
    principal: Reader,
    op_slug: str | None = None,
    track: Literal["main", "probe"] | None = None,
    kind: Literal["first", "retest", "retry", "restore"] | None = None,
    result: str | None = None,
    submission_id: str | None = None,
    problem_version_id: int | None = Query(None, ge=1),
    evaluation_round_id: int | None = Query(None, ge=1),
    all_versions: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    return {
        "items": ledger.submissions(
            session,
            principal,
            op_slug=op_slug,
            track=track,
            kind=kind,
            result=result,
            submission_id=submission_id,
            problem_version_id=problem_version_id,
            evaluation_round_id=evaluation_round_id,
            all_versions=all_versions,
            limit=limit,
            offset=offset,
        )
    }


@router.get("/audits")
def audits(
    session: Database,
    principal: Reader,
    op_slug: str | None = None,
    submission_id: str | None = None,
    action: str | None = None,
    problem_version_id: int | None = Query(None, ge=1),
    evaluation_round_id: int | None = Query(None, ge=1),
    all_versions: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
):
    return {
        "items": ledger.recent_audits(
            session,
            principal,
            action,
            op_slug,
            submission_id,
            limit,
            problem_version_id=problem_version_id,
            evaluation_round_id=evaluation_round_id,
            all_versions=all_versions,
        )
    }


@router.get("/grants")
def grants(
    session: Database,
    principal: Maintainer,
    op_slug: str | None = None,
    problem_version_id: int | None = Query(None, ge=1),
):
    return {
        "items": ledger.list_grants(session, principal, op_slug, problem_version_id)
    }


@router.put("/ops/{op_slug}/grant")
def grant(op_slug: str, body: Grant, session: Database, principal: Maintainer):
    return _write(session, principal, ledger.grant, body, op_slug=op_slug)


def _material(request, session, principal, id, operation):
    """Persist denials, and recheck operator access immediately before sending any bytes."""
    try:
        data = operation(session, principal, id)
    except ApiError as error:
        if error.code in {"SOURCE_FORBIDDEN", "SNAPSHOT_MISMATCH"}:
            ledger.audit_access_denial(session, principal, id, error.code)
            session.commit()
        raise
    session.commit()

    previous = request.state.material_guard

    def authorized():
        if not previous():
            return False
        try:
            with Session(request.app.state.database_engine) as db:
                set_team_context(db, principal)
                return ledger.can_read(db, principal, id)
        except (ApiError, SQLAlchemyError):
            return False

    request.state.material_guard = authorized
    return data


@router.get("/submissions/{id}/source")
def source(id: str, request: Request, session: Database, principal: Reader):
    return _material(request, session, principal, id, ledger.source)


@router.get("/submissions/{id}/evidence")
def evidence(id: str, request: Request, session: Database, principal: Reader):
    data = _material(request, session, principal, id, ledger.export_evidence)
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="apex-evidence.zip"'},
    )
