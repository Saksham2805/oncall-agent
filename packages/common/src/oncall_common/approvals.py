"""Approval tokens: proof that a human approved one specific write action.

The control-api mints a token after an operator approves a proposal. The token is bound to
the tool name and a hash of its exact arguments, expires quickly, and carries a unique id so
it can be used once. The gateway (and the actions server, as a second check) verify it;
the agent only carries it and cannot forge or alter it.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

ISSUER = "oncall-control-api"
AUDIENCE = "oncall-actions"
NON_BOUND_ARGS = frozenset({"approval_token", "dry_run"})
MIN_KEY_LENGTH = 32  # HS256 keys shorter than the hash output weaken the signature


def _require_key(secret: str) -> str:
    if len(secret) < MIN_KEY_LENGTH:
        raise ApprovalKeyError(f"approval key must be at least {MIN_KEY_LENGTH} characters")
    return secret


class ApprovalError(ValueError):
    pass


class ApprovalKeyError(ApprovalError):
    """Misconfigured key. A subclass of ApprovalError so callers fail closed (deny)."""


def hash_arguments(arguments: dict[str, Any]) -> str:
    """Hash of a call's arguments as sent. Unset (None) values are ignored so an omitted
    optional argument and an explicit null hash the same at every checkpoint."""
    bound = {k: v for k, v in arguments.items() if k not in NON_BOUND_ARGS and v is not None}
    canonical = json.dumps(bound, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def mint_approval(
    secret: str,
    tool: str,
    arguments: dict[str, Any],
    approved_by: str,
    incident_id: str | None = None,
    proposal_id: str | None = None,
    ttl: timedelta = timedelta(minutes=10),
) -> str:
    now = datetime.now(UTC)
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": approved_by,
        "iat": now,
        "exp": now + ttl,
        "jti": str(uuid.uuid4()),
        "tool": tool,
        "args_sha256": hash_arguments(arguments),
        "incident_id": incident_id,
        "proposal_id": proposal_id,
    }
    return jwt.encode(claims, _require_key(secret), algorithm="HS256")


def verify_approval(
    secret: str, token: str, tool: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Return the token's claims if it approves exactly this call, else raise ApprovalError."""
    try:
        claims = jwt.decode(
            token,
            _require_key(secret),
            algorithms=["HS256"],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": ["exp", "jti", "tool", "args_sha256"]},
        )
    except jwt.PyJWTError as exc:
        raise ApprovalError(f"invalid approval token: {exc}") from exc
    if claims["tool"] != tool:
        raise ApprovalError(f"approval is for {claims['tool']}, not {tool}")
    if claims["args_sha256"] != hash_arguments(arguments):
        raise ApprovalError("approval does not match these arguments")
    return claims
