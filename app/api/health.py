from typing import Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, TimeoutError

router = APIRouter(prefix="/health", tags=["health"])


class HealthStatus(BaseModel):
    status: Literal["ok", "unavailable"]


@router.get("/live")
def liveness() -> HealthStatus:
    return HealthStatus(status="ok")


@router.get(
    "/ready",
    responses={503: {"model": HealthStatus, "description": "Database unavailable"}},
)
def readiness(request: Request, response: Response) -> HealthStatus:
    try:
        with request.app.state.database_engine.connect() as connection:
            with connection.begin():
                connection.execute(
                    text(
                        "SET TRANSACTION READ ONLY; SET LOCAL statement_timeout = '2000ms'"
                    )
                )
                connection.execute(text("SELECT 1"))
    except (DBAPIError, TimeoutError):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthStatus(status="unavailable")
    return HealthStatus(status="ok")
