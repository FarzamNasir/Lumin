"""Settings, read from environment variables or a local .env file."""

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "local"
    # Secrets are SecretStr so they print as '**********' if they ever reach a log.
    database_url: SecretStr

    @property
    def sqlalchemy_url(self) -> URL:
        """The database address for normal use."""
        return normalize_database_url(self.database_url.get_secret_value())

    @property
    def migration_url(self) -> URL:
        """The database address for migrations, which need Neon's direct connection."""
        url = self.sqlalchemy_url
        if url.host and url.host.endswith(".neon.tech"):
            url = url.set(host=url.host.replace("-pooler.", ".", 1))
        return url


def normalize_database_url(raw: str) -> URL:
    """Name the driver explicitly, so a SQLAlchemy upgrade can't switch it."""
    url = make_url(raw.strip())
    if url.get_backend_name() not in ("postgresql", "postgres"):
        raise ValueError("DATABASE_URL must be a PostgreSQL address")
    return url.set(drivername="postgresql+psycopg")


@lru_cache
def get_settings() -> Settings:
    return Settings()
