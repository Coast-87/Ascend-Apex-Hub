import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import OperationalError, SQLAlchemyError, TimeoutError

from app.api.accounts import router as accounts_router
from app.api.batch_routes import router as batch_router
from app.api.dashboard_routes import router as dashboard_router
from app.api.facts_routes import router as facts_router
from app.api.flow import router as flow_router
from app.api.health import router as health_router
from app.api.intake import router as intake_router
from app.api.invites import router as invites_router
from app.api.ledger_routes import router as ledger_router
from app.api.maintainer import router as maintainer_router
from app.api.mcp_oauth import router as mcp_oauth_router
from app.api.platform_routes import router as platform_router
from app.api.submission_routes import router as submission_router
from app.api.welcome_routes import router as welcome_router
from app.db import create_database_engine
from app.errors import ApiError, ApiRequestMiddleware, error_response, request_id
from app.governance.verification_routes import router as verification_router
from app.mcp_oauth import issuer as mcp_oauth_issuer
from app.mcp_remote import create_mcp_asgi_app, mcp_server
from app.publisher.routes import router as publisher_router
from app.web import mount_dashboard

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    mcp_oauth_issuer()  # Validate the configured public origin before serving requests.
    engine = create_database_engine()
    application.state.database_engine = engine
    mgr = mcp_server.session_manager
    if getattr(mgr, "_has_started", False):
        mgr._has_started = False
        if hasattr(mgr, "_task_group"):
            mgr._task_group = None
    try:
        async with mgr.run():
            yield
    finally:
        if getattr(mgr, "_has_started", False):
            mgr._has_started = False
        if hasattr(mgr, "_task_group"):
            mgr._task_group = None
        engine.dispose()


app = FastAPI(title="Ascend Apex Platform", lifespan=lifespan)
app.add_middleware(ApiRequestMiddleware)
app.include_router(health_router)
app.include_router(accounts_router)
app.include_router(batch_router)
app.include_router(mcp_oauth_router)
app.include_router(welcome_router)
app.include_router(dashboard_router)
app.include_router(invites_router)
app.include_router(platform_router)
app.include_router(ledger_router)
app.include_router(submission_router)
app.include_router(facts_router)
app.include_router(intake_router)
app.include_router(flow_router)
app.include_router(maintainer_router)
app.include_router(publisher_router)
app.include_router(verification_router)
app.mount("/api/mcp", create_mcp_asgi_app(lambda: app.state))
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


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(request: Request, error: SQLAlchemyError):
    # Driver diagnostics can include row contents even with hidden bind parameters.
    identifier = request_id(request)
    logger.error("Database error %s request_id=%s", type(error).__name__, identifier)
    return error_response(
        ApiError(500, "DATABASE_ERROR", "Database operation failed"), identifier
    )
