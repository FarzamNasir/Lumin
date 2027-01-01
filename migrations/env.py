"""Runs database migrations. See the README for the commands."""

from alembic import context
from sqlalchemy import text

from lumin.config import get_settings
from lumin.db.models import Base
from lumin.db.session import make_engine

# Tests pass their own address. Everything else uses DATABASE_URL.
url = context.config.attributes.get("url") or get_settings().migration_url

engine = make_engine(url)
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        # A merge and both jobs update the tables, perhaps at the same time. Whoever comes
        # second waits here, and then finds that there is nothing left to do.
        connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('migrations'))"))
        context.run_migrations()
engine.dispose()
