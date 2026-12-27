"""Web-only greeting and city weather. No workspace data leaves the Hub."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.auth import SessionIdentity, require_session_user
from app.db import get_session
from app.errors import ApiError
from app.platform import welcome

router = APIRouter(prefix="/api/v1", tags=["welcome"])


def _authenticate(
    _user: Annotated[SessionIdentity, Depends(require_session_user)],
    session: Annotated[Session, Depends(get_session)],
) -> None:
    # End the read-only login lookup before waiting for an external forecast.
    session.close()


@router.get("/welcome", dependencies=[Depends(_authenticate)])
async def get_welcome(
    city: Annotated[str, Query(max_length=32)] = "shenzhen",
) -> welcome.Welcome:
    if city not in welcome.CITIES:
        raise ApiError(422, "UNKNOWN_CITY", "请选择支持的城市")
    return await welcome.get_welcome(city)
