from datetime import timedelta

import jwt
import pytest

from oncall_common.approvals import (
    ApprovalError,
    ApprovalKeyError,
    hash_arguments,
    mint_approval,
    verify_approval,
)

SECRET = "test-approval-key-0123456789abcdef"
ARGS = {"deployment": "checkout", "to_revision": 1}


def test_valid_approval_returns_claims() -> None:
    token = mint_approval(
        SECRET, "rollback_deployment", ARGS, approved_by="alice", incident_id="i-1"
    )
    claims = verify_approval(SECRET, token, "rollback_deployment", {**ARGS, "dry_run": False})
    assert claims["sub"] == "alice"
    assert claims["incident_id"] == "i-1"
    assert claims["jti"]


@pytest.mark.parametrize(
    ("secret", "tool", "args", "message"),
    [
        (
            "another-approval-key-0123456789abcdef",
            "rollback_deployment",
            ARGS,
            "invalid approval token",
        ),
        (SECRET, "scale_deployment", ARGS, "approval is for rollback_deployment"),
        (SECRET, "rollback_deployment", {"deployment": "payment"}, "does not match"),
    ],
)
def test_approval_is_bound_to_key_tool_and_arguments(
    secret: str, tool: str, args: dict, message: str
) -> None:
    token = mint_approval(SECRET, "rollback_deployment", ARGS, approved_by="alice")
    with pytest.raises(ApprovalError, match=message):
        verify_approval(secret, token, tool, args)


def test_expired_approval_is_rejected() -> None:
    token = mint_approval(
        SECRET, "rollback_deployment", ARGS, approved_by="a", ttl=timedelta(seconds=-1)
    )
    with pytest.raises(ApprovalError, match="expired"):
        verify_approval(SECRET, token, "rollback_deployment", ARGS)


def test_tampered_claims_are_rejected() -> None:
    token = mint_approval(SECRET, "restart_deployment", {"deployment": "cart"}, approved_by="a")
    claims = jwt.decode(token, options={"verify_signature": False})
    claims["args_sha256"] = hash_arguments({"deployment": "checkout"})
    forged = jwt.encode(claims, "guessed-approval-key-0123456789abcdef", algorithm="HS256")
    with pytest.raises(ApprovalError, match="invalid"):
        verify_approval(SECRET, forged, "restart_deployment", {"deployment": "checkout"})


def test_argument_hash_ignores_dry_run_token_and_unset_values() -> None:
    base = hash_arguments({"deployment": "x"})
    assert (
        hash_arguments(
            {"deployment": "x", "dry_run": False, "approval_token": "t", "to_revision": None}
        )
        == base
    )
    assert hash_arguments({"deployment": "x", "to_revision": 2}) != base


def test_short_keys_are_refused() -> None:
    with pytest.raises(ApprovalKeyError):
        mint_approval("short", "restart_deployment", {"deployment": "x"}, approved_by="a")
