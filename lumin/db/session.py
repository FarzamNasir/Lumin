"""Database connections."""

from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from lumin.config import get_settings


def make_engine(url: URL) -> Engine:
    return create_engine(
        url,
        # Neon sleeps when idle, so check a connection is alive before using it.
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=3,
        # Neon's pooler shares connections, which breaks prepared statements.
        connect_args={"prepare_threshold": None, "connect_timeout": 15},
        # Keeps names and emails out of error messages. Job logs are public.
        hide_parameters=True,
    )


@lru_cache
def get_engine() -> Engine:
    return make_engine(get_settings().sqlalchemy_url)


def new_session() -> Session:
    """Use as `with new_session() as session, session.begin():`"""
    return Session(get_engine(), expire_on_commit=False)
