from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import OperationalError, TimeoutError

from app.api.accounts import router as accounts_router
from app.api.flow import router as flow_router
from app.api.health import router as health_router
from app.api.intake import router as intake_router
from app.api.maintainer import router as maintainer_router
from app.db import create_database_engine
from app.errors import ApiError, ApiRequestMiddleware, error_response, request_id
from app.governance.verification_routes import router as verification_router
from app.publisher.routes import router as publisher_router
from app.web import mount_dashboard


@asynccontextmanager
async def lifespan(application: FastAPI):
    engine = create_database_engine()
    application.state.database_engine = engine
    try:
        yield
    finally:
        engine.dispose()


app = FastAPI(title="Ascend Apex Hub", lifespan=lifespan)
app.add_middleware(ApiRequestMiddleware)
app.include_router(health_router)
app.include_router(accounts_router)
app.include_router(intake_router)
app.include_router(flow_router)
app.include_router(maintainer_router)
app.include_router(publisher_router)
app.include_router(verification_router)
mount_dashboard(app)


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, error: ApiError):
    return error_response(error, request_id(request))


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, error: RequestValidationError):
    details = [
        {"location": list(item["loc"]), "type": item["type"]}
        for item in error.errors()[:30]
    ]
    return error_response(
        ApiError(422, "SCHEMA_INVALID", "Request validation failed"),
        request_id(request),
        details=details,
    )


@app.exception_handler(OperationalError)
@app.exception_handler(TimeoutError)
async def unavailable_handler(request: Request, error: Exception):
    return error_response(
        ApiError(
            503, "SERVICE_UNAVAILABLE", "Database operation unavailable", retryable=True
        ),
        request_id(request),
    )
