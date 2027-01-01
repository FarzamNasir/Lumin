"""Settings, read from environment variables or a local .env file."""

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url


class Settings(BaseSettings):
    # Without hide_input, an error about one setting prints the others, secrets included.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    environment: str = "local"
    # Secrets are SecretStr so they print as '**********' if they ever reach a log.
    database_url: SecretStr
    groq_api_key: SecretStr = SecretStr("")
    llm_model: str = "openai/gpt-oss-120b"
    resend_api_key: SecretStr = SecretStr("")
    sender: str = "Lumin <news@luminnews.dev>"
    # The website, for links in emails. Never taken from a request, because those can lie.
    base_url: str = "https://luminnews.dev"

    # Cloudflare Turnstile, which keeps programs from signing people up. Without these two,
    # nobody can sign up.
    turnstile_site_key: str = ""
    turnstile_secret_key: SecretStr = SecretStr("")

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
