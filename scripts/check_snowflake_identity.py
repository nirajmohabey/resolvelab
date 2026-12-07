"""Verify the ResolveLab reader's default identity without selecting a warehouse."""
import json
import os
import re
import sys
import time
from uuid import UUID, uuid4

import httpx

from resolvelab.cortex_agent import authorization_headers
from resolvelab.schemas import DomainError


USER = "RESOLVELAB_A100_APP"
ROLE = "RESOLVELAB_A100_READER"
IDENTITY_SQL = "SELECT CURRENT_USER(), CURRENT_ROLE(), CURRENT_ORGANIZATION_NAME(), CURRENT_ACCOUNT_NAME()"


class IdentityCheckError(Exception):
    """An operator-facing failure that is safe to print."""


def verify_reader():
    host = os.environ.get("RESOLVELAB_SNOWFLAKE_HOST", "").lower()
    account = os.environ.get("RESOLVELAB_SNOWFLAKE_ACCOUNT", "").upper().replace(".", "-")
    user = os.environ.get("RESOLVELAB_SNOWFLAKE_USER", "").upper()
    if (user != USER or not re.fullmatch(r"[A-Z0-9_]+-[A-Z0-9_-]+", account)
            or host != account.lower().replace("_", "-") + ".snowflakecomputing.com"):
        raise IdentityCheckError("Set the dedicated reader user, organization-account identifier and matching account hostname.")

    headers = {"Accept": "application/json", **authorization_headers()}
    with httpx.Client(base_url=f"https://{host}", timeout=20, follow_redirects=False, headers=headers) as client:
        # Omit role as well as warehouse: this check must observe the identity's actual default role.
        result = client.post("/api/v2/statements", params={"requestId": str(uuid4())},
                             json={"statement": IDENTITY_SQL, "timeout": 15})
        end = time.monotonic() + 20
        while result.status_code == 202 and time.monotonic() < end:
            handle = UUID(result.json()["statementHandle"])
            time.sleep(1)
            result = client.get(f"/api/v2/statements/{handle}")
        if result.status_code != 200:
            raise IdentityCheckError(f"Snowflake identity check failed (HTTP {result.status_code}).")
        body = result.json()

    row, = body["data"]
    actual_user, actual_role, organization, account_name = row
    if ((actual_user, actual_role) != (USER, ROLE) or f"{organization}-{account_name}" != account):
        raise IdentityCheckError("The active Snowflake account, user or default role differs from the configured reader.")
    return {"status": "passed", "user": actual_user, "role": actual_role, "organization": organization,
            "account": account_name, "statement_id": str(UUID(body["statementHandle"]))}


if __name__ == "__main__":
    try:
        print(json.dumps(verify_reader()))
    except (DomainError, IdentityCheckError) as exc:
        sys.exit(str(exc))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        sys.exit("Could not verify the configured Snowflake reader identity.")
