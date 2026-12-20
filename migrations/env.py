from alembic import context
from sqlalchemy import text

from app.db import create_database_engine, database_url
from app.governance import verification
from app.models import Base
from app.platform import models as platform_models
from app.publisher import models as publisher_models

assert platform_models.Base is publisher_models.Base is verification.Base is Base

if context.is_offline_mode():
    context.configure(url=database_url(), target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_database_engine()
    try:
        with engine.connect() as connection:
            connection.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS alembic_version "
                    "(version_num VARCHAR(128) NOT NULL PRIMARY KEY)"
                )
            )
            connection.execute(
                text(
                    "ALTER TABLE alembic_version "
                    "ALTER COLUMN version_num TYPE VARCHAR(128)"
                )
            )
            connection.commit()
            context.configure(connection=connection, target_metadata=Base.metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
