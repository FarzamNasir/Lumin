"""Test setup.

Database tests use a small private Postgres that starts and stops by itself.
On GitHub they use a Postgres 18 service instead, through TEST_DATABASE_URL.
They never read DATABASE_URL, and refuse any database that isn't on this machine.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from lumin.config import normalize_database_url
from lumin.db.session import make_engine

ROOT = Path(__file__).parent.parent


def alembic_config(url: URL) -> Config:
    config = Config(ROOT / "alembic.ini")
    config.attributes["url"] = url
    return config


@pytest.fixture(scope="session")
def server_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[URL]:
    if raw := os.getenv("TEST_DATABASE_URL"):
        url = normalize_database_url(raw)
        if url.host not in ("localhost", "127.0.0.1"):
            pytest.exit("TEST_DATABASE_URL must be on this machine", returncode=2)
        yield url
        return

    import pixeltable_pgserver

    server = pixeltable_pgserver.get_server(
        tmp_path_factory.mktemp("postgres"), cleanup_mode="stop"
    )
    yield normalize_database_url(server.get_uri())
    server.cleanup()


@pytest.fixture(scope="session")
def fresh_database(server_url: URL):
    """Creates empty databases, and removes them afterwards."""
    admin = make_engine(server_url).execution_options(isolation_level="AUTOCOMMIT")
    created: list[str] = []

    def create(name: str) -> URL:
        # The process number lets several test runs share one server.
        name = f"lumin_test_{os.getpid()}_{name}"
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        created.append(name)
        return server_url.set(database=name)

    yield create
    with admin.connect() as connection:
        for name in created:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture(scope="session")
def engine(fresh_database) -> Iterator[Engine]:
    url = fresh_database("main")
    command.upgrade(alembic_config(url), "head")
    engine = make_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    """A session whose changes are undone after each test."""
    with engine.connect() as connection:
        outer = connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as session:
            yield session
        outer.rollback()


def avoid(thing, *words):
    """How the AI describes one thing that a reader avoids."""
    return {"thing": thing, "words": words}
