from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.api.maintainer import Maintainer
from app.auth import Principal, require_scope
from app.db import get_session
from app.platform import submission

router = APIRouter(prefix="/api/v1/submissions", tags=["submissions"])
Database = Annotated[Session, Depends(get_session)]
Writer = Annotated[Principal, Depends(require_scope("proposals:write"))]


@router.get("/apex_submit.py")
def download_submit_cli(
    principal: Annotated[Principal, Depends(require_scope("knowledge:read"))],
):
    path = Path(__file__).resolve().parents[2] / "clients" / "apex_submit.py"
    return FileResponse(path, media_type="text/x-python", filename=path.name)


@router.put("/reference/{op_slug}")
def put_reference(
    op_slug: submission.Operator,
    body: submission.Reference,
    session: Database,
    principal: Maintainer,
):
    result = submission.set_reference(session, principal, op_slug, body)
    session.commit()
    return result


@router.get("/reference/{op_slug}")
def get_reference(
    op_slug: submission.Operator,
    track: submission.Track,
    session: Database,
    principal: Writer,
):
    return submission.reference_for(session, principal, op_slug, track)


@router.post("/blocked")
def blocked(body: submission.Blocked, session: Database, principal: Writer):
    result = submission.blocked(session, principal, body)
    session.commit()
    return result


@router.post("/check")
def check(body: dict, session: Database, principal: Writer):
    result = submission.check(session, principal, body)
    session.commit()
    return result


@router.post("/confirm", status_code=201)
def confirm(
    body: dict,
    session: Database,
    principal: Writer,
    x_apex_judge_token: Annotated[str | None, Header()] = None,
):
    result = submission.confirm(session, principal, body, x_apex_judge_token)
    session.commit()
    return result


@router.post("/report")
def report(body: dict, session: Database, principal: Writer):
    result = submission.report(session, principal, body)
    session.commit()
    return result


@router.get("/requests/{request_id}")
def request_status(request_id: UUID, session: Database, principal: Writer):
    return submission.request_status(session, principal, request_id)


@router.post("/requests/{request_id}/not-received")
def not_received(
    request_id: UUID, body: submission.NotReceived, session: Database, principal: Writer
):
    result = submission.not_received(session, principal, request_id, body)
    session.commit()
    return result
