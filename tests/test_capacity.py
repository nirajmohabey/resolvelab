"""Capacity checks use the isolated test database and no external providers."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import text

from resolvelab import api, db, service
from resolvelab.auth import fixture_principal
from resolvelab.schemas import DomainError
from resolvelab.security import provider_turn


def test_case_budget_is_atomic_and_replays_survive(actor, monkeypatch):
    monkeypatch.setattr(service, "environment", lambda: "production")
    body = {"message": "Where is my order?"}
    first = service.create_case(actor, body, "first")

    def create(index):
        try:
            service.create_case(actor, body, "case-" + str(index))
            return 201
        except DomainError as exc:
            return exc.status

    with ThreadPoolExecutor(max_workers=3) as workers:
        outcomes = list(workers.map(create, range(6)))
    assert 201 in outcomes and 429 in outcomes
    with db.transaction(actor) as conn:
        assert conn.execute(text("""SELECT count(*) FROM resolvelab.cases
            WHERE created_by=:actor AND created_at >= now() - interval '1 minute'"""),
            {"actor": actor.actor_id}).scalar_one() == 5
    assert service.create_case(actor, body, "first") == first
    monkeypatch.setenv("CASE_DB_LIMIT_MIB", "1")
    assert create(100) == 503
    assert service.create_case(actor, body, "first") == first


def test_public_liveness_and_private_cached_readiness(client, monkeypatch):
    monkeypatch.setattr(api, "environment", lambda: "production")
    monkeypatch.setattr(api, "_probe_cache", None)
    calls = []
    monkeypatch.setattr(api, "_deep_readiness", lambda: calls.append(1) or {"status": "ready"})
    monkeypatch.delenv("READINESS_SECRET", raising=False)
    assert client.get("/health/live").status_code == 200
    url = "https://testserver/health/ready"
    assert client.get(url).status_code == 401
    secret = uuid4().hex
    monkeypatch.setenv("READINESS_SECRET", secret)
    assert client.get(url).status_code == 401
    assert not calls
    for _ in range(2):
        assert client.get(url, headers={"Authorization": "Bearer " + secret}).status_code == 200
    assert len(calls) == 1
    assert client.get(url).status_code == 401


@pytest.fixture
def paid_limits(monkeypatch):
    monkeypatch.setenv("OPENAI_TURN_CENTS", "1")
    monkeypatch.setenv("OPENAI_TURN_TOKENS", "1000")
    monkeypatch.setenv("PROVIDER_DAILY_CENTS", "100")
    monkeypatch.setenv("PROVIDER_DAILY_TOKENS", "100000")
    for step in ("before", "after"):
        with db.admin_engine.begin() as conn:
            assert conn.execute(text("SELECT current_database()")).scalar_one() == "resolvelab_test"
            conn.execute(text("TRUNCATE resolvelab.provider_calls"))
        if step == "before":
            yield


def test_shared_reservations_reject_duplicates_and_limit_inflight(actor, paid_limits):
    def turn(name):
        return provider_turn(actor, "openai", service.fingerprint(name))

    with turn("one"):
        with pytest.raises(DomainError, match="capacity"), turn("one"):
            pytest.fail("duplicate call")
        with turn("two"):
            with pytest.raises(DomainError, match="capacity"), turn("three"):
                pytest.fail("too many in flight")
    with turn("three"):
        pass


@pytest.mark.parametrize("field,limit", [("PROVIDER_DAILY_CENTS", "1"), ("PROVIDER_DAILY_TOKENS", "1000")])
def test_provider_failure_still_debits_shared_budget(actor, paid_limits, monkeypatch, field, limit):
    monkeypatch.setenv(field, limit)
    with pytest.raises(TimeoutError), provider_turn(actor, "openai", service.fingerprint("alpha")):
        raise TimeoutError()
    with pytest.raises(DomainError, match="capacity"), provider_turn(
        fixture_principal("beta-operator"), "openai", service.fingerprint("beta")
    ):
        pytest.fail("unexpected call")
