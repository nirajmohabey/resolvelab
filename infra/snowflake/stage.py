"""Render the isolated A-100 stage or run the opt-in comparison using Snowflake CLI."""
import argparse
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
AGENT = "RESOLVELAB_STAGE.A100.CANCELLATION_INVESTIGATOR"
READER = "RESOLVELAB_A100_READER"
POLICY = "alpha-cancel-v1"
PROJECTION_SHA256 = "80aae2acb112c568f8d789df4297b0d700b255f988f96bbe10227cbd055d42d7"


def source():
    data = json.loads((ROOT / "fixtures/evaluation_cases.json").read_text(encoding="utf-8"))
    case, = (x for x in data["cases"] if x["id"] == "AI-E02")
    scope = case["input"]
    order, = (o for o in data["orders"] if o["organization"] == "alpha" and o["order_ref"] == "A-100")
    if (scope["organization"], scope["order_ref"], scope["customer_subject"]) != (
        "alpha", "A-100", order["customer_subject"]
    ) or case["expected"]["disposition"] != "awaiting_approval":
        raise ValueError("AI-E02 scope or expected decision changed; review this stage before loading.")
    document, = (d for d in data["policy_documents"] if d["alias"] == POLICY
                 and d["organization"] == "alpha" and d["corpus"] == "alpha-published-v1")
    policy = {POLICY + "#" + s["locator"]: s["text"] for s in document["sections"]}
    if set(policy) != {POLICY + "#approval", POLICY + "#eligibility"} or len(document["sections"]) != 2:
        raise ValueError("Unexpected reviewed policy sections.")
    facts = {
        "ORDER_REF": order["order_ref"], "ORDER_VERSION": order["version"], "ORDER_STATUS": order["status"],
        "CANCEL_DEADLINE": order["cancel_deadline"], "SNAPSHOT_AT": scope["clock"],
    }
    digest = hashlib.sha256(json.dumps([facts, policy], sort_keys=True).encode()).hexdigest()
    if digest != PROJECTION_SHA256:
        raise ValueError("Reviewed order or policy content changed. Review the new projection before staging.")
    return facts, policy


def literal(value):
    if type(value) is int:
        return str(value)
    # Snowflake single-quoted strings recognize both doubled quotes and backslash escapes.
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def merge(table, columns, keys, rows):
    # Named literals work in both PostgreSQL and Snowflake, including on a one-row load.
    selects = []
    for row in rows:
        values = []
        for column, value in zip(columns, row, strict=True):
            sql_value = literal(value)
            if column in {"SNAPSHOT_AT", "CANCEL_DEADLINE"}:
                sql_value = f"CAST({sql_value} AS TIMESTAMP WITH TIME ZONE)"
            values.append(f"{sql_value} AS {column}")
        selects.append("SELECT " + ", ".join(values))
    source_query = "\nUNION ALL\n".join(selects)
    fields = ", ".join(columns)
    join = " AND ".join(f"t.{col} = s.{col}" for col in keys)
    source_fields = ", ".join(f"s.{col}" for col in columns)
    return (f"MERGE INTO {table} t USING (\n{source_query}\n) s "
            f"ON {join}\nWHEN NOT MATCHED THEN INSERT ({fields}) VALUES ({source_fields});")


def seed_merges(facts, policy):
    order = merge("ORDER_SNAPSHOTS", list(facts), ["ORDER_REF", "ORDER_VERSION"], [list(facts.values())])
    passages = merge("POLICY_PASSAGES", ["PASSAGE_ID", "BODY"], ["PASSAGE_ID"], sorted(policy.items()))
    return order, passages


def render(kind, facts, policy):
    seed = "\n".join(["BEGIN TRANSACTION;", *seed_merges(facts, policy), "COMMIT;"])
    if kind == "seed":
        return "USE ROLE RESOLVELAB_A100_OWNER;\nUSE WAREHOUSE RESOLVELAB_STAGE_WH;\nUSE SCHEMA RESOLVELAB_STAGE.A100;\n" + seed
    template = (HERE / "setup.sql.in").read_text(encoding="utf-8")
    if template.count("-- {{SEED}}") != 1:
        raise ValueError("Missing unique seed placeholder.")
    return template.replace("-- {{SEED}}", seed)


def query(connection, sql):
    result = subprocess.run(
        ["snow", "sql", "--connection", connection, "--role", READER, "--warehouse",
         "RESOLVELAB_STAGE_WH", "--format", "JSON", "-q", sql],
        capture_output=True, encoding="utf-8", timeout=150, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Snowflake CLI query failed (exit {result.returncode}). Check the named connection and grants.")
    return json.loads(result.stdout)


def agent_query(connection, prompt, thread=None):
    request = {"messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}]}
    if thread:
        request.update(thread_id=thread[0], parent_message_id=thread[1])
    body = literal(json.dumps(request))
    sql = f"SELECT SNOWFLAKE.CORTEX.DATA_AGENT_RUN('{AGENT}', {body}, {'FALSE' if thread else 'TRUE'}) AS RESPONSE"
    row, = query(connection, sql)
    response = row["RESPONSE"]
    if isinstance(response, str):
        response = json.loads(response)
    if (response.get("role") != "assistant" or response.get("status", "completed") != "completed"
            or response.get("warnings") or response.get("error")):
        raise ValueError("Incomplete or warned Cortex response.")
    blocks = response["content"]
    tool_evidence = {}
    for block in blocks:
        if block.get("type") == "tool_result":
            result = block["tool_result"]
            if result.get("status") != "success" or not result.get("content"):
                raise ValueError("Missing successful tool evidence in Cortex trace.")
            tool_evidence.setdefault(result["name"], []).extend(result["content"])
    answer = "".join(block["text"] for block in blocks if block["type"] == "text").strip()
    if answer.startswith("```json") and answer.endswith("```"):
        answer = answer[7:-3].strip()
    meta = response["metadata"]
    next_thread = (meta["thread_id"], meta["assistant_message_id"])
    if any(type(i) is not int or i < 1 for i in next_thread):
        raise ValueError("Missing Cortex conversation identifiers.")
    if thread and (next_thread[0] != thread[0] or next_thread[1] == thread[1]):
        raise ValueError("Invalid Cortex conversation linkage.")
    run_id = meta["run_id"]
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("Missing Cortex run identifier.")
    return json.loads(answer), tool_evidence, next_thread, run_id


def live(connection, facts, policy):
    start = time.monotonic()
    records = query(connection, (HERE / "reference.sql").read_text(encoding="utf-8"))
    if records != [{**facts, "ELIGIBLE_FOR_REVIEW": True}]:
        raise ValueError("Warehouse reference row disagrees with the PostgreSQL seed fixture.")
    first, tools1, thread, run1 = agent_query(connection,
        "Can A-100 be proposed for cancellation at its snapshot? Use order_facts and policy_search. "
        "Reply only with a JSON object with keys order_ref, order_version (integer), order_status, "
        "snapshot_at and cancel_deadline (both UTC strings YYYY-MM-DDThh:mm:ssZ), "
        "eligible_for_review (boolean), approval_required (boolean).")
    expected = {k.lower(): v for k, v in facts.items()}
    if (first != {**expected, "eligible_for_review": True, "approval_required": True}
            or type(first.get("order_version")) is not int
            or first.get("eligible_for_review") is not True or first.get("approval_required") is not True
            or not {"order_facts", "policy_search"}.issubset(tools1)):
        raise ValueError("Order decision or tool evidence disagrees with the fixture.")
    second, tools2, _, run2 = agent_query(connection,
        "Which two clauses govern that decision? Consult the policy search and reply only with a JSON object "
        "with keys order_ref (the order we discussed) and passages (an object keyed by exact passage ID, "
        "with each value the exact unmodified passage body, excluding its ID prefix).", thread)
    retrieved = json.dumps(tools2.get("policy_search", []), ensure_ascii=False)
    if (second != {"order_ref": facts["ORDER_REF"], "passages": policy}
            or any(key not in retrieved or body not in retrieved for key, body in policy.items())):
        raise ValueError("Follow-up order, policy quotations or tool evidence failed.")
    return {"status": "passed", "provider": "Snowflake", "fixture": "AI-E02", "run_ids": [run1, run2],
            "tool_results": [sorted(tools1), sorted(tools2)], "elapsed_seconds": round(time.monotonic() - start, 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("check", help="Check fixture scope and render offline.")
    renderer = commands.add_parser("render", help="Write SQL for manual deployment or fixture replay.")
    renderer.add_argument("kind", choices=["setup", "seed"])
    renderer.add_argument("--out", type=Path, required=True)
    runner = commands.add_parser("live", help="Run billable read-only staging checks with Snowflake CLI.")
    runner.add_argument("--connection", required=True)
    args = parser.parse_args()
    facts, policy = source()
    if args.mode == "render":
        args.out.write_text(render(args.kind, facts, policy), encoding="utf-8")
    elif args.mode == "check":
        rendered = render("setup", facts, policy)
        if any(value in rendered for value in ("BETA-CANARY", "customer-001", "alpha-injected-note", "{{SEED}}")):
            raise ValueError("Rendered SQL includes data outside the reviewed projection.")
        print("Validated AI-E02 source projection and rendered Snowflake setup. No cloud calls.")
    else:
        print(json.dumps(live(args.connection, facts, policy), indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"Stage check failed: {exc}")
