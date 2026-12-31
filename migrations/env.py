from alembic import context
from sqlalchemy import text

from app.db import create_database_engine, database_url
from app.governance import verification
from app.models import Base
from app.platform import fact_models, ledger_models, submission
from app.platform import models as platform_models
from app.publisher import models as publisher_models

assert fact_models.Base is ledger_models.Base is submission.Base is Base
assert platform_models.Base is publisher_models.Base is verification.Base is Base


def migrate(connection):
    if connection.scalar(text("SELECT to_regclass('public.op_states') IS NOT NULL")):
        raise RuntimeError(
            "H11 database detected. Use an isolated restore for the first batch."
        )
    connection.execute(
        text(
            "CREATE TABLE IF NOT EXISTS alembic_version "
            "(version_num VARCHAR(128) NOT NULL PRIMARY KEY)"
        )
    )
    connection.execute(
        text("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(128)")
    )
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(url=database_url(), target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
elif (external := context.config.attributes.get("connection")) is not None:
    # The restore tool owns the transaction, including the history projection.
    if not external.in_transaction():
        raise RuntimeError("An external migration connection needs a transaction.")
    migrate(external)
else:
    engine = create_database_engine()
    try:
        with engine.begin() as connection:
            migrate(connection)
    finally:
        engine.dispose()
