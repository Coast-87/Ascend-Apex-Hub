from os import getenv

from fastapi import Request
from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.orm import Session


def database_url() -> URL:
    # An empty DSN lets libpq read the standard PG* environment variables.
    url = make_url(getenv("APEX_DATABASE_URL", "postgresql+psycopg://"))
    if url.drivername != "postgresql+psycopg":
        raise ValueError("APEX_DATABASE_URL must use the postgresql+psycopg driver")
    return url


def create_database_engine() -> Engine:
    return create_engine(
        database_url(),
        connect_args={"connect_timeout": 3},
        pool_timeout=3,
        pool_pre_ping=True,
        hide_parameters=True,
    )


def get_session(request: Request):
    with Session(request.app.state.database_engine, expire_on_commit=False) as session:
        yield session
