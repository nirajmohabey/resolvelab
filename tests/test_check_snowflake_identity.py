import importlib.util
import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest


spec = importlib.util.spec_from_file_location(
    "check_snowflake_identity", Path(__file__).resolve().parents[1] / "scripts/check_snowflake_identity.py",
)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_ACCOUNT", "demo-fixture")
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_HOST", "demo-fixture.snowflakecomputing.com")
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_USER", check.USER)
    monkeypatch.setattr(check, "authorization_headers", lambda: {"Authorization": "Bearer mock"})
    monkeypatch.setattr(check.time, "sleep", lambda seconds: None)
    real_client = httpx.Client

    def connect(replies):
        calls = []
        def endpoint(request):
            calls.append(request)
            return replies.pop(0)
        monkeypatch.setattr(check.httpx, "Client", lambda **kwargs: real_client(
            transport=httpx.MockTransport(endpoint), **kwargs,
        ))
        return calls
    return connect


HANDLE = "75b2cad8-5ebd-4d0e-8228-e8a0ec32a479"


def test_default_identity_no_warehouse_no_cortex(reader):
    row = [check.USER, check.ROLE, "DEMO", "FIXTURE"]
    calls = reader([httpx.Response(202, json={"statementHandle": HANDLE, "statementStatusUrl": "https://invalid"}),
                    httpx.Response(200, json={"statementHandle": HANDLE, "data": [row]})])
    assert check.verify_reader() == {"status": "passed", "user": check.USER, "role": check.ROLE,
                                     "organization": "DEMO", "account": "FIXTURE", "statement_id": HANDLE}
    create, poll = calls
    assert create.url.host == poll.url.host == "demo-fixture.snowflakecomputing.com"
    assert create.method == "POST" and create.url.path == "/api/v2/statements"
    assert UUID(create.url.params["requestId"])
    assert "X-Snowflake-Role" not in create.headers
    assert json.loads(create.content) == {"statement": "SELECT CURRENT_USER(), CURRENT_ROLE(), "
                                          "CURRENT_ORGANIZATION_NAME(), CURRENT_ACCOUNT_NAME()", "timeout": 15}
    assert poll.method == "GET" and poll.url.path == f"/api/v2/statements/{HANDLE}"


@pytest.mark.parametrize("row", [
    ["OTHER", check.ROLE, "DEMO", "FIXTURE"], [check.USER, "PUBLIC", "DEMO", "FIXTURE"],
    [check.USER, check.ROLE, "OTHER", "FIXTURE"],
])
def test_identity_mismatch_fails(reader, row):
    reader([httpx.Response(200, json={"statementHandle": HANDLE, "data": [row]})])
    with pytest.raises(check.IdentityCheckError, match="differs"):
        check.verify_reader()


def test_invalid_hostname_stops_before_credentials(reader, monkeypatch):
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_HOST", "other.snowflakecomputing.com")
    monkeypatch.setattr(check, "authorization_headers", lambda: pytest.fail("Unexpected credential access"))
    calls = reader([])
    with pytest.raises(check.IdentityCheckError, match="hostname"):
        check.verify_reader()
    assert not calls


def test_upstream_error_is_sanitized(reader):
    reader([httpx.Response(403, json={"message": "private SQL diagnostic"})])
    with pytest.raises(check.IdentityCheckError) as failure:
        check.verify_reader()
    assert str(failure.value) == "Snowflake identity check failed (HTTP 403)."
