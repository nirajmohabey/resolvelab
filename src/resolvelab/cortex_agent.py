"""Read-only, two-turn client for the reviewed A-100 Snowflake staging agent."""
import base64
import hashlib
import json
import os
import re
import time
from functools import lru_cache
from pathlib import Path

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from .schemas import DomainError

AGENT_PATH = "/api/v2/databases/RESOLVELAB_STAGE/schemas/A100/agents/CANCELLATION_INVESTIGATOR:run"
SNAPSHOT_TIME = "2026-11-23T12:00:00Z"
QUESTIONS = {
    "eligibility": (
        "Can A-100 be proposed for cancellation at its snapshot? Use order_facts and policy_search. "
        "Reply only with a JSON object with keys order_ref, order_version (integer), order_status, "
        "snapshot_at and cancel_deadline (both UTC strings YYYY-MM-DDThh:mm:ssZ), "
        "eligible_for_review (boolean), approval_required (boolean)."
    ),
    "policy": (
        "Which two clauses govern that decision? Use policy_search. Reply only with a JSON object "
        "with keys order_ref (the order we discussed) and passages (an object keyed by exact passage ID, "
        "with each value the exact unmodified passage body, excluding its ID prefix)."
    ),
}


@lru_cache(maxsize=1)
def reviewed_fixture():
    path = Path(__file__).resolve().parents[2] / "fixtures/evaluation_cases.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    order, = (row for row in data["orders"] if row["organization"] == "alpha" and row["order_ref"] == "A-100")
    tenant, = (row["tenant_id"] for row in data["organizations"] if row["alias"] == "alpha")
    doc, = (row for row in data["policy_documents"] if row["organization"] == "alpha"
            and row["corpus"] == "alpha-published-v1" and row["alias"] == "alpha-cancel-v1")
    return tenant, order, {section["locator"]: section["text"] for section in doc["sections"]}


def _post(client, path, payload):
    with client.stream("POST", path, json=payload) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes(chunk_size=16384):
            if len(data) + len(chunk) > 1024 * 1024:
                raise ValueError("Oversized provider response")
            data.extend(chunk)
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError("Unexpected provider response")
    return result


def _positive_id(value):
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid provider message identifier")
    return value


def _answer(result, question):
    if result.get("warnings") or result.get("error") or result.get("status", "completed") != "completed":
        raise ValueError("Incomplete provider response")
    tools = {}
    parts = []
    for item in result["content"]:
        if item["type"] == "tool_result":
            outcome = item["tool_result"]
            if outcome["status"] != "success" or not outcome["content"]:
                raise ValueError("Missing tool evidence")
            tools.setdefault(outcome["name"], []).extend(outcome["content"])
        elif item["type"] == "text":
            parts.append(item["text"])
    required = {"order_facts", "policy_search"} if question == "eligibility" else {"policy_search"}
    if not required.issubset(tools):
        raise ValueError("Missing required tool outcomes")
    answer = "\n".join(parts).strip()
    if not 0 < len(answer) <= 12000:
        raise ValueError("Invalid provider answer")
    if answer.startswith("```json") and answer.endswith("```"):
        answer = answer[7:-3].strip()
    value = json.loads(answer)
    _, order, policy = reviewed_fixture()
    if question == "policy":
        passages = {f"alpha-cancel-v1#{locator}": body for locator, body in policy.items()}
        retrieved = json.dumps(tools["policy_search"], ensure_ascii=False)
        if value != {"order_ref": order["order_ref"], "passages": passages} or any(
            locator not in retrieved or body not in retrieved for locator, body in passages.items()
        ):
            raise ValueError("Unverified policy answer")
        return "\n".join(f"{locator} — {body}" for locator, body in passages.items())
    expected = {"order_ref": order["order_ref"], "order_version": order["version"], "order_status": order["status"],
                "snapshot_at": SNAPSHOT_TIME, "cancel_deadline": order["cancel_deadline"],
                "eligible_for_review": True, "approval_required": True}
    if (value != expected or type(value["order_version"]) is not int
            or value["eligible_for_review"] is not True or value["approval_required"] is not True):
        raise ValueError("Unverified eligibility answer")
    return (f"At {SNAPSHOT_TIME}, order {order['order_ref']} was {order['status']} at version {order['version']}. "
            f"Its cancellation deadline was {order['cancel_deadline']}. A cancellation proposal was eligible "
            "for review and required an approver.")


def authorization_headers() -> dict[str, str]:
    token = os.environ.get("RESOLVELAB_SNOWFLAKE_PAT")
    key_file = os.environ.get("RESOLVELAB_SNOWFLAKE_PRIVATE_KEY_FILE")
    if bool(token) == bool(key_file):
        raise DomainError(503, "cortex_not_configured", "Configure one Snowflake reader authentication method.")
    token_type = "PROGRAMMATIC_ACCESS_TOKEN"
    if key_file:
        try:
            account = os.environ["RESOLVELAB_SNOWFLAKE_ACCOUNT"].upper().replace(".", "-")
            user = os.environ["RESOLVELAB_SNOWFLAKE_USER"].upper()
            if not account or not user:
                raise ValueError("Missing reader identity")
            passphrase = os.environ.get("RESOLVELAB_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE")
            key = serialization.load_pem_private_key(
                Path(key_file).read_bytes(), passphrase.encode() if passphrase else None,
            )
            if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
                raise ValueError("Expected an RSA private key of at least 2048 bits")
            public_der = key.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            fingerprint = base64.b64encode(hashlib.sha256(public_der).digest()).decode("ascii")
            subject = f"{account}.{user}"
            issued = int(time.time())
            token = jwt.encode({"iss": f"{subject}.SHA256:{fingerprint}", "sub": subject,
                                "iat": issued, "exp": issued + 300}, key, algorithm="RS256")
            token_type = "KEYPAIR_JWT"
        except (KeyError, OSError, TypeError, ValueError, UnsupportedAlgorithm, jwt.PyJWTError):
            raise DomainError(503, "cortex_not_configured", "The Snowflake reader key-pair configuration is invalid.") from None
    return {"Authorization": f"Bearer {token}", "X-Snowflake-Authorization-Token-Type": token_type}


def run_turn(question, thread=None):
    host = os.environ.get("RESOLVELAB_SNOWFLAKE_HOST", "").lower()
    if not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*\.)+snowflakecomputing\.com", host):
        raise DomainError(503, "cortex_not_configured", "The Snowflake staging connection is not configured.")
    prompt = QUESTIONS[question]
    try:
        headers = {"Accept": "application/json", "X-Snowflake-Role": "RESOLVELAB_A100_READER", **authorization_headers()}
        with httpx.Client(base_url=f"https://{host}", timeout=httpx.Timeout(75, connect=5),
                          follow_redirects=False, headers=headers) as client:
            if thread is None:
                created = _post(client, "/api/v2/cortex/threads", {"origin_application": "ResolveLab"})
                thread_id, parent_id = _positive_id(created.get("thread_id")), 0
            else:
                thread_id, parent_id = thread
            result = _post(client, AGENT_PATH, {
                "thread_id": thread_id, "parent_message_id": parent_id, "stream": False,
                "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
            })
            meta = result["metadata"]
            if result["role"] != "assistant" or _positive_id(meta["thread_id"]) != thread_id:
                raise ValueError("Unexpected response thread")
            message_id = _positive_id(meta["assistant_message_id"])
            if message_id == parent_id:
                raise ValueError("Unexpected repeated provider message")
            return _answer(result, question), (thread_id, message_id)
    except (httpx.HTTPError, KeyError, TypeError, ValueError, RecursionError):
        # Provider diagnostics can include SQL, table content or authorization details.
        raise DomainError(503, "cortex_unavailable", "The Snowflake investigation could not complete. Try again.", True) from None
