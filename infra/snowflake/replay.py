"""Reconcile the two-pass stage load with the seeded local PostgreSQL application."""
import json
import os
from datetime import datetime

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from resolvelab.seed import fixture_id
from stage import POLICY, ROOT, seed_merges, source


def replay():
    load_dotenv(ROOT / ".env")
    url = make_url(os.environ["DATABASE_URL"])
    if (os.environ.get("APP_ENV") != "local" or url.host not in {"127.0.0.1", "::1", "localhost", "db"}
            or url.drivername != "postgresql+psycopg" or url.query):
        raise ValueError("Replay requires the direct local PostgreSQL fixture connection.")
    facts, policy = source()
    fixture = json.loads((ROOT / "fixtures/evaluation_cases.json").read_text(encoding="utf-8"))
    org, = (o for o in fixture["organizations"] if o["alias"] == "alpha")
    params = {"tenant": org["tenant_id"], "order": facts["ORDER_REF"], "document": POLICY,
              "corpus": fixture_id("alpha", "alpha-published-v1")}
    expected_order = (facts["ORDER_REF"], facts["ORDER_VERSION"], facts["ORDER_STATUS"],
                      datetime.fromisoformat(facts["CANCEL_DEADLINE"]))
    snapshot = datetime.fromisoformat(facts["SNAPSHOT_AT"])
    engine = create_engine(url, connect_args={"connect_timeout": 5})
    with engine.connect() as conn:
        # The temp tables and all writes disappear on rollback (including on failure).
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
        conn.exec_driver_sql("SET LOCAL search_path = pg_temp")
        conn.execute(text("SELECT set_config('app.tenant_id', :tenant, true)"), params)
        orders = conn.execute(text("""
            SELECT order_ref, version, status, cancel_deadline FROM resolvelab.fixture_orders
            WHERE tenant_id = CAST(:tenant AS uuid) AND order_ref = :order AND customer_subject = 'customer-001'
        """), params).all()
        passages = conn.execute(text("""
            SELECT d.source_label || '#' || c.locator, c.body FROM resolvelab.documents d
            JOIN resolvelab.chunks c USING (tenant_id, corpus_id, document_id)
            JOIN resolvelab.corpus_versions v USING (tenant_id, corpus_id)
            WHERE d.tenant_id = CAST(:tenant AS uuid) AND d.corpus_id = CAST(:corpus AS uuid)
            AND d.source_label = :document AND d.access_scope = 'support' AND v.state = 'published'
            ORDER BY c.locator
        """), params).all()
        if orders != [expected_order] or passages != sorted(policy.items()):
            raise ValueError("Local application evidence differs from the reviewed fixture snapshot.")

        conn.exec_driver_sql("""CREATE TEMP TABLE ORDER_SNAPSHOTS (
            order_ref text, order_version integer, order_status text,
            cancel_deadline timestamptz, snapshot_at timestamptz, PRIMARY KEY(order_ref, order_version))""")
        conn.exec_driver_sql("CREATE TEMP TABLE POLICY_PASSAGES (passage_id text PRIMARY KEY, body text)")
        for _ in range(2):
            for statement in seed_merges(facts, policy):
                conn.exec_driver_sql(statement)
        staged_orders = conn.exec_driver_sql("SELECT * FROM ORDER_SNAPSHOTS").all()
        staged_passages = conn.exec_driver_sql("SELECT * FROM POLICY_PASSAGES ORDER BY passage_id").all()
        if staged_orders != [(*expected_order, snapshot)] or staged_passages != passages:
            raise ValueError("SQL replay did not preserve exactly one order revision and both published passages.")
    print("PostgreSQL replay passed: two loads, one A-100 revision, two matching published passages.")


if __name__ == "__main__":
    replay()
