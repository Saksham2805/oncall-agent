"""The enforcement path every tool call takes through the gateway:

authenticated principal -> explicit dry_run for writes -> approval verification
-> Cedar decision -> audit (deny, or reserve) -> forward -> redact -> audit result
"""

import json
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Any

import structlog
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token, get_http_headers
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from oncall_common.approvals import ApprovalError, verify_approval
from oncall_gateway.audit import (
    MAX_STORED_RESULT,
    ApprovalReusedError,
    AuditLog,
    AuditUnavailableError,
)
from oncall_gateway.auth import parse_principal
from oncall_gateway.policy import PolicyEngine
from oncall_gateway.redact import Redactor

log = structlog.get_logger(__name__)
INCIDENT_HEADER = "x-oncall-incident-id"
INVESTIGATION_HEADER = "x-oncall-investigation-id"


@dataclass(frozen=True)
class Approval:
    valid: bool
    reason: str
    jti: str | None = None
    approver: str | None = None


def _uuid_or_none(value: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if value else None
    except ValueError:
        return None


class GatewayMiddleware(Middleware):
    def __init__(
        self, policy: PolicyEngine, audit: AuditLog, redactor: Redactor, approval_secret: str | None
    ) -> None:
        self.policy = policy
        self.audit = audit
        self.redactor = redactor
        self.approval_secret = approval_secret

    def check_approval(self, tool: str, args: dict[str, Any]) -> Approval:
        token = args.get("approval_token")
        if not token:
            return Approval(False, "no approval token")
        if not self.approval_secret:
            return Approval(False, "approvals are disabled (no key configured)")
        try:
            claims = verify_approval(self.approval_secret, token, tool, args)
        except ApprovalError as exc:
            return Approval(False, str(exc))
        return Approval(True, "approval verified", jti=claims["jti"], approver=claims.get("sub"))

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        access = get_access_token()
        if access is None:  # the auth layer rejects these first; belt and braces
            raise ToolError("unauthenticated")
        principal = parse_principal(access)
        tool = context.message.name
        args = context.message.arguments
        if args is None:
            args = {}
            context.message.arguments = args
        group = self.policy.group_of(tool)

        # A write without an explicit dry_run is a preview: make that explicit before the
        # policy decision and before forwarding, so both sides see the same thing.
        if group == "write" and args.get("dry_run") is None:
            args["dry_run"] = True
        approval = (
            self.check_approval(tool, args)
            if group == "write" and args["dry_run"] is False
            else Approval(False, "not needed")
        )
        cedar_context: dict[str, Any] = {
            "dry_run": bool(args.get("dry_run", False)),
            "approval_valid": approval.valid,
        }
        if isinstance(args.get("replicas"), int):
            cedar_context["replicas"] = args["replicas"]
        decision = self.policy.decide(principal, tool, cedar_context)

        headers = get_http_headers(include={INCIDENT_HEADER, INVESTIGATION_HEADER})
        stored_args, arg_redactions = self.redactor.redact(
            {
                k: (f"<approval jti={approval.jti}>" if k == "approval_token" else v)
                for k, v in args.items()
            }
        )
        base = {
            "principal": str(principal),
            "tool": tool,
            "arguments": stored_args,
            "incident_id": _uuid_or_none(headers.get(INCIDENT_HEADER)),
            "investigation_id": _uuid_or_none(headers.get(INVESTIGATION_HEADER)),
        }
        if not decision.allowed:
            reason = decision.reason
            if group == "write" and args.get("dry_run") is False and not approval.valid:
                reason = f"{reason} (approval: {approval.reason})"
            await self._record_denied(reason, base)
            log.info("tool_call_denied", principal=str(principal), tool=tool, reason=reason)
            raise ToolError(f"denied: {reason}")

        try:
            call_id = await self.audit.start(
                reason=decision.reason, approval_jti=approval.jti, **base
            )
        except ApprovalReusedError:
            reason = "approval token has already been used"
            await self._record_denied(reason, base)
            raise ToolError(f"denied: {reason}") from None
        except AuditUnavailableError as exc:
            log.error("audit_unavailable", tool=tool, error=str(exc))
            raise ToolError("denied: audit log unavailable") from None

        started = time.perf_counter()
        try:
            result = await call_next(context)
        except ToolError as exc:
            await self.audit.finish(
                call_id, is_error=True, result={"error": str(exc)[:2000]},
                latency_ms=int((time.perf_counter() - started) * 1000),
            )  # fmt: skip
            raise
        redacted, counts = self._redact_result(result)
        redacted_counts = counts + arg_redactions
        stored = (
            redacted.structured_content
            if redacted.structured_content is not None
            else _text_of(redacted)
        )
        size = len(json.dumps(stored, default=str))
        await self.audit.finish(
            call_id,
            is_error=bool(getattr(result, "is_error", False)),
            latency_ms=int((time.perf_counter() - started) * 1000),
            result=stored if size <= MAX_STORED_RESULT else {"truncated": True, "bytes": size},
            result_bytes=size,
            redactions=dict(redacted_counts),
        )
        return redacted

    async def _record_denied(self, reason: str, base: dict[str, Any]) -> None:
        try:
            await self.audit.record_denied(reason=reason, **base)
        except AuditUnavailableError as exc:  # still denied; just not recorded
            log.error("audit_unavailable", tool=base["tool"], error=str(exc))

    def _redact_result(self, result: ToolResult) -> tuple[ToolResult, Counter[str]]:
        counts: Counter[str] = Counter()
        content = []
        for block in result.content or []:
            if isinstance(block, TextContent):
                block = TextContent(type="text", text=self.redactor.redact_text(block.text, counts))
            content.append(block)
        # Text blocks usually repeat the structured content; count redactions once.
        structured_counts: Counter[str] = Counter()
        structured = (
            self.redactor.redact(result.structured_content, structured_counts)[0]
            if result.structured_content is not None
            else None
        )
        total = counts if counts else structured_counts
        return (
            ToolResult(
                content=content,
                structured_content=structured,
                meta=result.meta,
                is_error=bool(getattr(result, "is_error", False)),
            ),
            total,
        )


def _text_of(result: ToolResult) -> str:
    return "\n".join(b.text for b in result.content or [] if isinstance(b, TextContent))[
        :MAX_STORED_RESULT
    ]
