import pytest

from lumin.config import Settings, normalize_database_url

NEON = "postgresql://user:s3cret@ep-example-pooler.c-10.eu-central-1.aws.neon.tech/lumin?sslmode=require"


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg2"])
def test_driver_is_always_named(scheme):
    url = normalize_database_url(f"{scheme}://user:pw@host/db")
    assert url.drivername == "postgresql+psycopg"


def test_other_databases_are_refused():
    with pytest.raises(ValueError, match="PostgreSQL"):
        normalize_database_url("sqlite:///file.db")


def test_migrations_use_the_direct_connection():
    settings = Settings(database_url=NEON, _env_file=None)
    assert settings.sqlalchemy_url.host.startswith("ep-example-pooler.")
    assert settings.migration_url.host == "ep-example.c-10.eu-central-1.aws.neon.tech"
    assert settings.migration_url.query["sslmode"] == "require"


def test_password_is_not_printed():
    settings = Settings(database_url=NEON, _env_file=None)
    assert "s3cret" not in f"{settings!r} {settings} {settings.sqlalchemy_url!r}"
