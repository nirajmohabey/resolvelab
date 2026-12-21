"""Case-scoped cancellation evidence. Only the normal approval service can act."""
from datetime import UTC, datetime, timedelta
import os

import jwt
from sqlalchemy import text

from . import cortex_agent, service
from .auth import assert_member, demo_enabled
from .db import primitive, rows, transaction
from .schemas import DomainError
from .security import consume_budget, provider_turn


def _signing_key():
    key = os.environ.get("RESOLVELAB_INVESTIGATION_SIGNING_KEY")
    if not key and demo_enabled() and os.environ.get("RESOLVELAB_INVESTIGATION_MODE", "reference") == "reference":
        key = os.environ.get("AUTH_SECRET")
    return key if key and len(key) >= 32 else None


def authorized_order(conn, p, record):
    if not _signing_key() or p.role not in service.WRITE_ROLES:
        return None
    tenant, fixture_order, _ = cortex_agent.reviewed_fixture()
    if (p.tenant_id != tenant or record["order_ref"] != fixture_order["order_ref"]
            or not p.customer_subject == record["customer_subject"] == fixture_order["customer_subject"]):
        return None
    return service._query_one(conn, """SELECT order_ref, status, version, cancel_deadline, updated_at
        FROM resolvelab.fixture_orders WHERE tenant_id=:tenant AND order_ref=:order_ref
        AND customer_subject=:subject""",
        {"tenant": p.tenant_id, "order_ref": record["order_ref"], "subject": p.customer_subject})


def _snapshot(principal, case_id):
    now = service.clock()
    with transaction(principal) as conn:
        p = assert_member(conn, principal, service.WRITE_ROLES)
        case = service._case(conn, p, case_id)
        order = authorized_order(conn, p, case)
        if not order:
            raise DomainError(404, "investigation_unavailable", "This case is outside the A-100 investigation.")
        release = service._release(conn, p, case["release_id"])
        params = {"tenant": p.tenant_id, "corpus": release["corpus_id"], "now": now}
        if release["corpus_state"] != "published":
            raise DomainError(409, "stale_corpus", "The case policy is no longer published.")
        # Look up the identified public clauses. No other tenant, document or case text leaves this service.
        citations = rows(conn.execute(text("""SELECT c.chunk_id, c.corpus_id, c.document_id,
                   c.locator, c.body AS text, d.title, d.source_label
            FROM resolvelab.chunks c JOIN resolvelab.documents d USING(tenant_id,corpus_id,document_id)
            WHERE c.tenant_id=:tenant AND c.corpus_id=:corpus AND d.source_label='alpha-cancel-v1'
              AND d.access_scope='support' AND d.effective_at<=:now AND c.locator IN ('eligibility','approval')
            ORDER BY c.locator DESC LIMIT 3"""), params))
        if len(citations) != 2 or {row["locator"] for row in citations} != {"approval", "eligibility"}:
            raise DomainError(409, "missing_evidence", "The two published cancellation clauses could not be verified.")
        if {item["locator"]: item["text"] for item in citations} != cortex_agent.reviewed_fixture()[2]:
            raise DomainError(409, "stale_policy", "These policy clauses differ from the reviewed investigation. Request policy review.")
        reason, answer = service.cancellation_assessment(order, now)
        snapshot = primitive({
            "order_ref": order["order_ref"], "order_status": order["status"], "order_version": order["version"],
            "order_updated_at": order["updated_at"], "cancel_deadline": order["cancel_deadline"],
            "reason_code": reason, "answer": answer,
            "citations": citations,
        })
        binding = service.fingerprint([p.tenant_id, p.actor_id, p.customer_subject, p.role, case_id,
                                       case["version"], case["release_id"], snapshot])
        return snapshot, binding, now


def _stale():
    return DomainError(409, "stale_investigation", "The investigation expired or its evidence changed. Check eligibility again.")


def investigate_case(principal, case_id, body):
    snapshot, binding, now = _snapshot(principal, case_id)
    mode = os.environ.get("RESOLVELAB_INVESTIGATION_MODE", "reference")
    if mode not in {"snowflake", "reference"}:
        raise DomainError(503, "investigation_not_configured", "The investigation provider is not configured.")
    # A signed, short-lived handle binds a provider thread to a member, case and evidence revision.
    context = service.fingerprint([binding, mode, os.environ.get("RESOLVELAB_SNOWFLAKE_HOST", "")])
    key = _signing_key()
    thread = None
    if body.question == "policy":
        try:
            prior = jwt.decode(body.continuation or "", key, algorithms=["HS256"],
                               audience="resolvelab-case-investigation", options={"require": ["exp"]})
        except jwt.PyJWTError:
            raise _stale() from None
        if prior.get("context") != context:
            raise _stale()
        thread = prior["thread"]
    elif body.continuation is not None:
        raise DomainError(422, "unexpected_continuation", "Start the eligibility check without a continuation.")
    agent_answer = None
    if mode == "snowflake":
        _, fixture_order, _ = cortex_agent.reviewed_fixture()
        if (snapshot["reason_code"] != "approval_required" or snapshot["order_version"] != fixture_order["version"]
                or snapshot["order_status"] != fixture_order["status"]
                or datetime.fromisoformat(snapshot["cancel_deadline"]) != datetime.fromisoformat(fixture_order["cancel_deadline"])):
            raise DomainError(409, "stale_warehouse_fixture", "Current evidence differs from the staged Snowflake snapshot. Use the case's current evidence.")
        consume_budget(f"cortex-investigation:{principal.tenant_id}:{principal.actor_id}", 6)
        operation = service.fingerprint([context, body.question])
        with provider_turn(principal, "snowflake", operation):
            agent_answer, thread = cortex_agent.run_turn(body.question, thread)
        snapshot, checked_binding, now = _snapshot(principal, case_id)
        if binding != checked_binding:
            raise _stale()
    token = None
    if body.question == "eligibility":
        token = jwt.encode({"aud": "resolvelab-case-investigation", "context": context, "thread": thread,
                            "exp": datetime.now(UTC) + timedelta(minutes=15)}, key, algorithm="HS256")
    else:
        snapshot["answer"] = "The eligibility clause defines the status and deadline checks. The approval clause requires approval of the exact proposal and order version."
    return {**snapshot, "mode": mode, "question": body.question, "as_of": primitive(now), "continuation": token,
            "agent_answer": agent_answer, "agent_as_of": cortex_agent.SNAPSHOT_TIME if agent_answer else None}
