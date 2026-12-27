"""Read-only, workspace-scoped supplements to the workflow overview."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth import Principal, require_scope
from app.db import get_session
from app.platform.dashboard import dashboard_summary

router = APIRouter(prefix="/api/v1", tags=["dashboard"])


@router.get("/dashboard")
def dashboard(
    session: Annotated[Session, Depends(get_session)],
    principal: Annotated[Principal, Depends(require_scope("knowledge:read"))],
):
    return dashboard_summary(
        session,
        principal.space_id,
        can_review="maintainer:write" in principal.scopes,
    )
