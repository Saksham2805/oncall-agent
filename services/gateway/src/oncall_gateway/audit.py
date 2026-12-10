"""Audit log: one row per tool call, allowed or denied, written before and after the call.

Recording an allowed write's approval id up front, under a unique index, is what makes an
approval single-use: a second call with the same token fails to insert and is denied. If
the log cannot be written at all, callers deny the call: no audit, no action.
"""

import uuid
from typing import Any

import anyio
import structlog
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from oncall_common.db.models import ToolCall
from oncall_common.db.session import transaction

MAX_STORED_RESULT = 64_000
APPROVAL_INDEX = "tool_calls_approval_jti_key"
log = structlog.get_logger(__name__)


class ApprovalReusedError(Exception):
    pass


class AuditUnavailableError(Exception):
    """The audit log could not be written. Callers must fail closed."""


class AuditLog:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    async def record_denied(self, **fields: Any) -> None:
        try:
            await anyio.to_thread.run_sync(lambda: self._insert(decision="deny", **fields))
        except Exception as exc:
            raise AuditUnavailableError(str(exc)) from exc

    async def start(self, **fields: Any) -> uuid.UUID:
        try:
            return await anyio.to_thread.run_sync(lambda: self._insert(decision="allow", **fields))
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            if constraint == APPROVAL_INDEX:
                raise ApprovalReusedError from exc
            raise AuditUnavailableError(str(exc.orig)) from exc
        except Exception as exc:
            raise AuditUnavailableError(str(exc)) from exc

    async def finish(self, call_id: uuid.UUID, **fields: Any) -> None:
        def run() -> None:
            with transaction(self._factory) as session:
                session.execute(update(ToolCall).where(ToolCall.id == call_id).values(**fields))

        # The call already happened; a failed update loses result detail, not the record.
        try:
            await anyio.to_thread.run_sync(run)
        except Exception as exc:
            log.error("audit_finish_failed", call_id=str(call_id), error=str(exc))

    def _insert(self, **fields: Any) -> uuid.UUID:
        call_id = uuid.uuid4()
        with transaction(self._factory) as session:
            session.add(ToolCall(id=call_id, **fields))
        return call_id
