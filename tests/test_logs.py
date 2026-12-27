"""Job logs are public, so errors must not repeat secrets or personal data."""

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, OperationalError

from lumin.config import Settings
from lumin.db.models import Subscriber
from lumin.logs import safe_error


def test_a_missing_setting_does_not_print_the_others(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_secret")
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    assert "gsk_secret" not in str(caught.value)
    assert safe_error(caught.value) == "ValidationError (database_url missing)"


def test_database_errors_do_not_print_personal_data(session):
    session.add(Subscriber(email="Reader@Example.com", name="Ann", manage_token="t"))
    with pytest.raises(IntegrityError) as caught:
        session.flush()
    message = safe_error(caught.value)
    assert message.startswith("IntegrityError")
    assert "Example" not in message


def test_connection_errors_do_not_print_the_address():
    error = OperationalError("SELECT 1", {}, Exception("connection to db.host.test failed"))
    assert safe_error(error) == "OperationalError"


def test_web_errors_show_only_the_status():
    request = httpx.Request("GET", "https://s.test/?key=secret")
    error = httpx.HTTPStatusError("x", request=request, response=httpx.Response(503))
    assert safe_error(error) == "HTTP 503"
