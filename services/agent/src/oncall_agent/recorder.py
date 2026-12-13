"""Writes what the agent does to Postgres: timeline events the UI streams, the investigation
row (status, spend), and incident status changes."""

import uuid
from datetime import UTC, datetime
from typing import Any

import anyio
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from oncall_common.db.incidents import (
    append_event,
    count_firing_alerts,
    resolve_if_clear,
    set_status,
)
from oncall_common.db.models import CLOSED_STATUSES, Document, Incident, Investigation
from oncall_common.db.session import transaction


class Recorder:
    def __init__(
        self, factory: sessionmaker[Session], incident_id: uuid.UUID, investigation_id: uuid.UUID
    ) -> None:
        self._factory = factory
        self.incident_id = incident_id
        self.investigation_id = investigation_id

    async def event(self, type_: str, payload: dict[str, Any]) -> None:
        def run() -> None:
            with transaction(self._factory) as session:
                append_event(session, self.incident_id, type_, payload)

        await anyio.to_thread.run_sync(run)

    async def save_progress(
        self, spend: dict[str, Any], status: str | None = None, finished: bool = False
    ) -> None:
        def run() -> None:
            with transaction(self._factory) as session:
                inv = session.get(Investigation, self.investigation_id, with_for_update=True)
                if inv is None:
                    return
                inv.llm_calls = spend["llm_calls"]
                inv.tool_calls = spend["tool_calls"]
                inv.tokens_in = spend["tokens_in"]
                inv.tokens_out = spend["tokens_out"]
                inv.cost_usd = spend["cost_usd"]  # pyright: ignore[reportAttributeAccessIssue]
                if status:
                    inv.status = status
                if finished:
                    inv.finished_at = datetime.now(UTC)

        await anyio.to_thread.run_sync(run)

    async def stop_reason(self) -> str | None:
        """Why the investigation should stop now, or None to carry on.

        Checked between graph steps: an alert that flaps (fires, resolves a second later)
        must not cost a full investigation, and a merged incident is investigated through
        the incident that absorbed it.
        """

        def run() -> str | None:
            with transaction(self._factory) as session:
                incident = session.get(Incident, self.incident_id)
                if incident is None:
                    return "incident no longer exists"
                if incident.status in CLOSED_STATUSES:
                    return f"incident was {incident.status} during the investigation"
                if count_firing_alerts(session, incident.id) == 0:
                    return "all alerts resolved during the investigation"
                return None

        return await anyio.to_thread.run_sync(run)

    async def alerts_firing_count(self) -> int:
        """How many of this incident's alerts are still firing. Used by `verify` to check
        whether an executed fix actually cleared them."""

        def run() -> int:
            with transaction(self._factory) as session:
                return count_firing_alerts(session, self.incident_id)

        return await anyio.to_thread.run_sync(run)

    async def save_postmortem(
        self, incident_id: str, title: str, services: list[str], body: str
    ) -> None:
        """Upsert so a crash-and-retry of the postmortem step (the LLM call succeeded, the
        process died before this write) overwrites rather than violates the (kind, slug)
        uniqueness that `seed_runbooks` relies on for the same table."""
        slug = f"incident-{incident_id}"

        def run() -> None:
            with transaction(self._factory) as session:
                stmt = insert(Document).values(
                    kind="postmortem", slug=slug, title=f"Postmortem: {title}",
                    services=services, body=body,
                )  # fmt: skip
                session.execute(
                    stmt.on_conflict_do_update(
                        constraint="documents_kind_slug_key",
                        set_={"title": f"Postmortem: {title}", "services": services, "body": body},
                    )
                )

        await anyio.to_thread.run_sync(run)

    async def set_incident_status(self, status: str, reason: str) -> None:
        def run() -> None:
            with transaction(self._factory) as session:
                incident = session.get(Incident, self.incident_id, with_for_update=True)
                if incident is None or incident.status in CLOSED_STATUSES:
                    return
                set_status(session, incident, status, reason)
                if status == "monitoring":
                    resolve_if_clear(session, incident)

        await anyio.to_thread.run_sync(run)
