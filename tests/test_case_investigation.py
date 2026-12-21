"""The staging assistant is read-only, case-scoped and explicitly identified."""
import base64
import hashlib
import json
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from resolvelab import cortex_agent, service
from resolvelab.evaluate import approval_body, auth_headers, mutate, rows


@pytest.fixture(autouse=True)
def investigation_settings(monkeypatch):
    monkeypatch.delenv("RESOLVELAB_SNOWFLAKE_PAT", raising=False)
    monkeypatch.delenv("RESOLVELAB_SNOWFLAKE_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("RESOLVELAB_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", raising=False)
    monkeypatch.setenv("RESOLVELAB_INVESTIGATION_MODE", "reference")
    monkeypatch.setenv("RESOLVELAB_INVESTIGATION_SIGNING_KEY", "disposable-cortex-continuation-key-for-tests")
    monkeypatch.setenv("FIXTURE_CLOCK", "2026-11-23T12:00:00Z")


def case_path(actor, ref="A-100"):
    case = service.create_case(actor, {"message": "Please cancel my order.", "order_ref": ref}, str(uuid4()))
    return f"/v1/cases/{case['case_id']}"


def turn(client, path, question="eligibility", continuation=None, alias="alpha-operator"):
    body = {"question": question}
    if continuation is not None:
        body["continuation"] = continuation
    return client.post(path + "/investigation", headers=auth_headers(alias), json=body)


def test_read_only_two_turns_and_subject_bound_handles(client, actor):
    path = case_path(actor)
    assert client.get(path, headers=auth_headers()).json()["investigation_available"]
    first = turn(client, path).json()
    assert first["mode"] == "reference" and first["agent_answer"] is None
    assert first["reason_code"] == "approval_required" and first["order_version"] == 1
    follow = turn(client, path, "policy", first["continuation"]).json()
    assert follow["continuation"] is None
    assert {item["locator"] for item in follow["citations"]} == {"approval", "eligibility"}
    assert all(item["source_label"] == "alpha-cancel-v1" and item["text"] for item in follow["citations"])
    assert turn(client, case_path(actor), "policy", first["continuation"]).status_code == 409
    assert turn(client, path, "policy", first["continuation"], "alpha-approver-one").status_code == 409
    assert turn(client, path, "policy", "tampered").status_code == 409
    assert not rows(actor, "SELECT * FROM resolvelab.proposals")
    assert not rows(actor, "SELECT * FROM resolvelab.actions")


def test_scope_and_request_shape_before_provider_calls(client, actor, monkeypatch):
    monkeypatch.setenv("RESOLVELAB_INVESTIGATION_MODE", "snowflake")
    monkeypatch.setattr(cortex_agent, "run_turn", lambda *args: pytest.fail("Scope denial reached Cortex"))
    path = case_path(actor)
    assert client.post(path + "/investigation", json={"question": "eligibility"}).status_code == 401
    assert turn(client, path, alias="beta-operator").status_code == 404
    assert turn(client, path, alias="alpha-evaluator").status_code == 403
    assert turn(client, case_path(actor, "A-101")).status_code == 404
    assert turn(client, path, "arbitrary provider prompt").status_code == 422
    mutate(actor, "UPDATE resolvelab.fixture_orders SET customer_subject='customer-002' WHERE order_ref='A-100'")
    assert client.get(path, headers=auth_headers()).json()["investigation_available"] is False
    assert turn(client, path).status_code == 404


def test_two_turns_then_human_approval_replay_changes_order_once(client, actor):
    path = case_path(actor)
    first = turn(client, path).json()
    assert turn(client, path, "policy", first["continuation"]).status_code == 200
    assert not rows(actor, "SELECT * FROM resolvelab.actions")
    case = client.get(path, headers=auth_headers()).json()
    proposal = service.resolve_case(
        actor, case["case_id"], {"expected_case_version": case["version"]}, "investigation-resolve",
        faults={"routing_adapter": {"predicted_intent": "cancel_request", "routing_score": 0.99,
                                    "validation_threshold": 0.8}},
    )["proposal"]
    approval = f"/v1/proposals/{proposal['proposal_id']}/approve"
    body = approval_body(proposal)
    headers = auth_headers("alpha-approver-one", key="investigation-approval")
    receipt = client.post(approval, json=body, headers=headers)
    replay = client.post(approval, json=body, headers=headers)
    assert receipt.status_code == replay.status_code == 200
    assert receipt.json()["status"] == "succeeded" and replay.json()["action_id"] == receipt.json()["action_id"]
    assert len(rows(actor, "SELECT action_id FROM resolvelab.actions")) == 1
    assert rows(actor, "SELECT status,version FROM resolvelab.fixture_orders WHERE order_ref='A-100'") == [
        {"status": "cancelled", "version": first["order_version"] + 1}
    ]


def test_order_change_requires_new_investigation(client, actor, monkeypatch):
    path = case_path(actor)
    first = turn(client, path).json()
    mutate(actor, "UPDATE resolvelab.fixture_orders SET version=version+1,status='shipped' WHERE order_ref='A-100'")
    assert turn(client, path, "policy", first["continuation"]).json()["code"] == "stale_investigation"
    assert turn(client, path).json()["reason_code"] == "order_not_eligible"
    monkeypatch.setenv("RESOLVELAB_INVESTIGATION_MODE", "snowflake")
    assert turn(client, path).json()["code"] == "stale_warehouse_fixture"


def test_eligibility_deadline_and_policy_revision(client, actor, monkeypatch):
    path = case_path(actor)
    monkeypatch.setenv("FIXTURE_CLOCK", "2026-11-23T12:20:00Z")
    assert turn(client, path).json()["reason_code"] == "approval_required"
    monkeypatch.setenv("FIXTURE_CLOCK", "2026-11-23T12:20:01Z")
    assert turn(client, path).json()["reason_code"] == "cancellation_deadline_passed"
    monkeypatch.setenv("RESOLVELAB_INVESTIGATION_MODE", "snowflake")
    monkeypatch.setattr(cortex_agent, "run_turn", lambda *_: pytest.fail("Expired order reached Cortex"))
    assert turn(client, path).json()["code"] == "stale_warehouse_fixture"
    tenant, order, policy = cortex_agent.reviewed_fixture()
    monkeypatch.setattr(cortex_agent, "reviewed_fixture", lambda: (tenant, order, {**policy, "approval": "Revised rule"}))
    assert turn(client, path).json()["code"] == "stale_policy"


def test_managed_conversation_uses_server_bound_thread_and_rechecks_ownership(client, actor, monkeypatch):
    path = case_path(actor)
    monkeypatch.setenv("RESOLVELAB_INVESTIGATION_MODE", "snowflake")
    monkeypatch.setenv("SNOWFLAKE_TURN_CENTS", "1")
    monkeypatch.setenv("SNOWFLAKE_TURN_TOKENS", "1000")
    monkeypatch.setenv("PROVIDER_DAILY_CENTS", "100")
    monkeypatch.setenv("PROVIDER_DAILY_TOKENS", "100000")
    calls = []
    def answer(question, thread):
        calls.append((question, thread))
        return "Staging candidate text", (10, 11)
    monkeypatch.setattr(cortex_agent, "run_turn", answer)
    first = turn(client, path).json()
    second = turn(client, path, "policy", first["continuation"]).json()
    assert second["mode"] == "snowflake" and second["agent_answer"] == "Staging candidate text"
    assert second["agent_as_of"] == cortex_agent.SNAPSHOT_TIME
    assert calls == [("eligibility", None), ("policy", [10, 11])]
    def revoke(question, thread):
        mutate(actor, "UPDATE resolvelab.fixture_orders SET customer_subject='customer-002' WHERE order_ref='A-100'")
        return "Result no longer authorized", (10, 12)
    monkeypatch.setattr(cortex_agent, "run_turn", revoke)
    denied = turn(client, path)
    assert denied.status_code == 404 and "no longer authorized" not in denied.text
    assert not rows(actor, "SELECT * FROM resolvelab.actions")


@pytest.mark.parametrize("encrypted", [False, True])
def test_reader_jwt_for_snowflake(monkeypatch, tmp_path, encrypted):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path = tmp_path / "temporary.p8"
    encryption = serialization.NoEncryption()
    if encrypted:
        monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", "fixture-passphrase")
        encryption = serialization.BestAvailableEncryption(b"fixture-passphrase")
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption))
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_PRIVATE_KEY_FILE", str(key_path))
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_ACCOUNT", "mockorg.mockaccount")
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_USER", "fixture_reader")

    headers = cortex_agent.authorization_headers()
    assert headers["X-Snowflake-Authorization-Token-Type"] == "KEYPAIR_JWT"
    public = key.public_key()
    public_bytes = public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    fingerprint = base64.b64encode(hashlib.sha256(public_bytes).digest()).decode("ascii")
    claims = jwt.decode(headers["Authorization"].removeprefix("Bearer "), public, algorithms=["RS256"])
    assert claims["sub"] == "MOCKORG-MOCKACCOUNT.FIXTURE_READER"
    assert claims["iss"] == f"{claims['sub']}.SHA256:{fingerprint}"
    assert claims["exp"] - claims["iat"] == 300
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_PAT", "conflicting-token")
    with pytest.raises(service.DomainError, match="one Snowflake reader"):
        cortex_agent.authorization_headers()


def test_invalid_reader_key_is_reported_without_secret_or_local_path(monkeypatch, tmp_path):
    key_path = tmp_path / "secret-reader-location.p8"
    key_path.write_text("invalid private test material")
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_PRIVATE_KEY_FILE", str(key_path))
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_ACCOUNT", "fixture")
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_USER", "reader")
    with pytest.raises(service.DomainError) as error:
        cortex_agent.authorization_headers()
    assert error.value.code == "cortex_not_configured"
    assert "secret-reader-location" not in str(error.value) and "test material" not in str(error.value)


def test_provider_protocol_with_mock_transport_and_sanitized_failure(monkeypatch):
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_HOST", "demo.snowflakecomputing.com")
    monkeypatch.setenv("RESOLVELAB_SNOWFLAKE_PAT", "mock-pat")
    real_client = httpx.Client
    seen = []
    eligibility = {"order_ref": "A-100", "order_status": "pending", "order_version": 1,
                   "snapshot_at": "2026-11-23T12:00:00Z", "cancel_deadline": "2026-11-23T12:20:00Z",
                   "eligible_for_review": True, "approval_required": True}
    clauses = {f"alpha-cancel-v1#{k}": v for k, v in cortex_agent.reviewed_fixture()[2].items()}
    policy = {"order_ref": "A-100", "passages": clauses}
    def outcome(name, content):
        return {"type": "tool_result", "tool_result": {
            "name": name, "status": "success", "content": [{"type": "json", "json": content}]}}
    tools = [outcome("order_facts", eligibility), outcome("policy_search", clauses)]
    def blocks(value):
        return [*tools, {"type": "thinking", "thinking": "internal"}, {"type": "text", "text": json.dumps(value)}]
    result = {"role": "assistant", "metadata": {"thread_id": 20, "assistant_message_id": 21},
              "content": blocks(eligibility)}
    unavailable = False
    def endpoint(request):
        assert request.headers["Authorization"] == "Bearer mock-pat"
        assert request.headers["X-Snowflake-Authorization-Token-Type"] == "PROGRAMMATIC_ACCESS_TOKEN"
        assert request.headers["X-Snowflake-Role"] == "RESOLVELAB_A100_READER"
        payload = json.loads(request.content)
        seen.append((request.url.path, payload))
        if request.url.path.endswith("/threads"):
            return httpx.Response(201, json={"thread_id": 20})
        if unavailable:
            return httpx.Response(403, text="private upstream diagnostics")
        return httpx.Response(200, json=result)
    monkeypatch.setattr(cortex_agent.httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(endpoint), **kwargs))
    answer, thread = cortex_agent.run_turn("eligibility")
    assert "order A-100 was pending at version 1" in answer and thread == (20, 21)
    assert seen[1][0] == cortex_agent.AGENT_PATH
    assert seen[1][1]["messages"][0]["content"][0]["text"] == cortex_agent.QUESTIONS["eligibility"]
    result["content"] = blocks(policy)
    result["metadata"]["assistant_message_id"] = 22
    answer, next_thread = cortex_agent.run_turn("policy", thread)
    assert all(clause in answer for clause in clauses.values()) and next_thread == (20, 22)
    unavailable = True
    with pytest.raises(service.DomainError) as error:
        cortex_agent.run_turn("policy", thread)
    assert error.value.code == "cortex_unavailable" and "private" not in str(error.value)
    assert seen[-1][1]["parent_message_id"] == 21 and seen[-1][1]["thread_id"] == 20
    unavailable = False
    result["content"] = blocks(eligibility)
    text = {"type": "text", "text": json.dumps(eligibility)}
    for invalid in [
        {"warnings": [{"code": "399569"}]}, {"error": {"message": "private detail"}}, {"status": "failed"},
        {"content": [text]}, {"content": [tools[0], text]}, {"content": [tools[1], text]},
        {"content": [*tools, {"type": "tool_result", "tool_result": {"status": "error"}}, text]},
    ]:
        with monkeypatch.context() as patch:
            for key, value in invalid.items():
                patch.setitem(result, key, value)
            with pytest.raises(service.DomainError) as failure:
                cortex_agent.run_turn("eligibility")
            assert failure.value.code == "cortex_unavailable"
    for change in [{"order_ref": "A-101"}, {"order_version": True}, {"order_version": 2}, {"order_status": "shipped"},
                   {"snapshot_at": eligibility["cancel_deadline"]}, {"cancel_deadline": eligibility["snapshot_at"]},
                   {"eligible_for_review": False}, {"approval_required": 1}, {"extra_prose": "already cancelled"}]:
        result["content"] = blocks({**eligibility, **change})
        with pytest.raises(service.DomainError, match="could not complete"):
            cortex_agent.run_turn("eligibility")
    for changed in [{"alpha-cancel-v1#approval": "Automatic approval"}, {"alpha-cancel-v1#unreviewed": "New rule"}]:
        result["content"] = blocks({**policy, "passages": {**clauses, **changed}})
        with pytest.raises(service.DomainError, match="could not complete"):
            cortex_agent.run_turn("policy", thread)
    result["content"] = [outcome("policy_search", {"unrelated": "unverified"}), blocks(policy)[-1]]
    with pytest.raises(service.DomainError, match="could not complete"):
        cortex_agent.run_turn("policy", thread)
