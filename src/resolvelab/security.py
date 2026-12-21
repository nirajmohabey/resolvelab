"""Shared request budgets and browser policy without trusting forwarded clients."""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from uuid import uuid4

from sqlalchemy import text

from .db import engine, transaction
from .schemas import DomainError


def strict_request_json(body: bytes):
    """Bound JSON nesting and reject ambiguous/nonstandard values before routing."""
    value = body.decode("utf-8")
    depth, quoted, escaped = 0, False, False
    for character in value:
        if quoted:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quoted = False
        elif character == '"':
            quoted = True
        elif character in "[{":
            depth += 1
            if depth > 32:
                raise ValueError("JSON nesting exceeds the request contract")
        elif character in "]}":
            depth -= 1

    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise ValueError("Duplicate JSON object key")
            result[key] = item
        return result

    def invalid_constant(value):
        raise ValueError("Nonfinite JSON constant")

    return json.loads(value, object_pairs_hook=pairs, parse_constant=invalid_constant)


def consume_budget(scope, quota, window=60):
    key = sha256(scope.encode()).hexdigest()
    with engine.begin() as conn:
        result = conn.execute(text("SELECT * FROM resolvelab.consume_rate_limit(:key,:quota,:window)"),
                              {"key": key, "quota": max(1, min(int(quota), 10000)), "window": window}).mappings().one()
    if not result["allowed"]:
        error = DomainError(429, "rate_limited", "The request budget is exhausted. Retry after the stated delay.", True)
        error.retry_after = result["retry_after"]
        raise error


def actor_budget(principal):
    consume_budget(f"actor:{principal.tenant_id}:{principal.actor_id}", os.environ.get("ACTOR_REQUESTS_PER_MINUTE", "300"))


@contextmanager
def provider_turn(principal, provider, operation):
    """Reserve the operator's worst-case turn cost before leaving the database."""
    try:
        limits = {
            "cents": int(os.environ[f"{provider.upper()}_TURN_CENTS"]),
            "tokens": int(os.environ[f"{provider.upper()}_TURN_TOKENS"]),
            "max_cents": int(os.environ["PROVIDER_DAILY_CENTS"]),
            "max_tokens": int(os.environ["PROVIDER_DAILY_TOKENS"]),
        }
        if not all(1 <= value <= 2_000_000_000 for value in limits.values()):
            raise ValueError
    except (KeyError, ValueError):
        raise DomainError(503, "provider_budget_missing", "Configure the provider usage limits first.") from None
    call_id = uuid4()
    with transaction(principal) as conn:
        admitted = conn.execute(text("""SELECT resolvelab.reserve_turn(
            :id,:provider,:operation,:cents,:tokens,:max_cents,:max_tokens)"""),
            {"id": call_id, "provider": provider, "operation": operation, **limits}).scalar_one()
    if not admitted:
        raise DomainError(429, "provider_capacity", "Provider capacity is unavailable. Retry later.", True)
    success = False
    try:
        yield
        success = True
    finally:
        with transaction(principal) as conn:
            conn.execute(text("SELECT resolvelab.finish_turn(:id,:success)"), {"id": call_id, "success": success})


def browser_policy(path):
    from urllib.parse import urlsplit
    from .config import public_auth_config
    scripts = "'self'"
    styles = "'self' 'unsafe-inline' https://fonts.googleapis.com"
    if path in {"/docs", "/redoc"}:
        scripts += " 'unsafe-inline' https://cdn.jsdelivr.net"
        styles += " https://cdn.jsdelivr.net"
    connects="'self'"
    configured=public_auth_config()
    if configured["mode"]=="oidc" and configured["configured"]:
        origins={urlsplit(configured[key]).scheme+"://"+urlsplit(configured[key]).netloc for key in ("token_endpoint","jwks_uri")}
        connects+=" "+" ".join(sorted(origins))
    metrics_frame = "frame-src https://portfolio-niraj-mohabeys-projects.vercel.app/demo-metrics.html; " if path == "/" else ""
    return (f"{metrics_frame}default-src 'none'; script-src {scripts}; style-src {styles}; "
            f"font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src {connects}; "
            "base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'")
