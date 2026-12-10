"""Incident operations shared by the correlator and the agent."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from oncall_common.db.models import Alert, Incident, IncidentEvent

# Statuses from which an incident may close by itself once its alerts clear. In the
# other active statuses the agent is mid-decision and owns the transition.
AUTO_RESOLVABLE = ("open", "monitoring")


def append_event(
    session: Session, incident_id: uuid.UUID, type_: str, payload: dict[str, Any] | None = None
) -> IncidentEvent:
    event = IncidentEvent(incident_id=incident_id, type=type_, payload=payload or {})
    session.add(event)
    session.flush()
    return event


def count_firing_alerts(session: Session, incident_id: uuid.UUID) -> int:
    return (
        session.scalar(
            select(func.count())
            .select_from(Alert)
            .where(Alert.incident_id == incident_id, Alert.status == "firing")
        )
        or 0
    )


def set_status(session: Session, incident: Incident, status: str, reason: str) -> None:
    if incident.status == status:
        return
    previous = incident.status
    incident.status = status
    if status == "resolved":
        incident.resolved_at = datetime.now(UTC)
    append_event(
        session, incident.id, "status_changed", {"from": previous, "to": status, "reason": reason}
    )


def resolve_if_clear(session: Session, incident: Incident) -> bool:
    """Close the incident if it has no firing alerts and nobody is acting on it."""
    if incident.status not in AUTO_RESOLVABLE:
        return False
    if count_firing_alerts(session, incident.id) > 0:
        return False
    set_status(session, incident, "resolved", "all alerts resolved")
    return True
