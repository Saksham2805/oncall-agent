"""Placeholder investigation. Phase 4 replaces this with the LangGraph agent.

It exercises the real contract end to end: records an investigation, moves the incident
through investigating -> monitoring ("report only"), and closes it if its alerts have
already cleared. Re-invoking with the same thread is a no-op, as a resumed real run would be.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from oncall_common.db.incidents import append_event, resolve_if_clear, set_status
from oncall_common.db.models import CLOSED_STATUSES, Incident, Investigation
from oncall_common.schemas import AgentTask

AGENT_VERSION = "stub-0"


def run_stub(session: Session, task: AgentTask) -> dict[str, str]:
    incident = session.get(Incident, task.incident_id, with_for_update=True)
    if incident is None:
        return {"status": "not_found"}

    existing = session.scalars(
        select(Investigation).where(
            Investigation.incident_id == task.incident_id,
            Investigation.thread_id == task.thread_id,
        )
    ).first()
    if existing is not None:
        return {"status": "already_done", "investigation_id": str(existing.id)}
    if incident.status in CLOSED_STATUSES:
        return {"status": "skipped_closed"}

    investigation = Investigation(
        id=uuid.uuid4(),
        incident_id=incident.id,
        thread_id=task.thread_id,
        status="completed",
        agent_version=AGENT_VERSION,
        model_config_={"stub": True},
        finished_at=datetime.now(UTC),
    )
    session.add(investigation)
    set_status(session, incident, "investigating", "investigation started")
    append_event(
        session,
        incident.id,
        "investigation_finished",
        {
            "investigation_id": str(investigation.id),
            "agent_version": AGENT_VERSION,
            "summary": "Stub agent: no investigation performed (Phase 4 adds the real agent).",
        },
    )
    set_status(session, incident, "monitoring", "report only: no action proposed")
    resolve_if_clear(session, incident)
    return {"status": "completed", "investigation_id": str(investigation.id)}
