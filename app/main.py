from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.health import router as health_router
from app.db import create_database_engine


@asynccontextmanager
async def lifespan(application: FastAPI):
    engine = create_database_engine()
    application.state.database_engine = engine
    try:
        yield
    finally:
        engine.dispose()


app = FastAPI(title="Ascend Apex Hub", lifespan=lifespan)
app.include_router(health_router)
