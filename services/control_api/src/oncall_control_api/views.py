"""Response shapes and read queries."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from oncall_common.db.models import CLOSED_STATUSES, Alert, Incident, IncidentEvent


class IncidentSummary(BaseModel):
    id: uuid.UUID
    title: str
    status: str
    severity: str
    services: list[str]
    opened_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    alerts_firing: int
    alerts_total: int


class AlertView(BaseModel):
    id: uuid.UUID
    alertname: str
    service: str
    severity: str
    status: str
    summary: str | None
    starts_at: datetime
    ends_at: datetime | None
    labels: dict[str, Any]


class EventView(BaseModel):
    id: int
    ts: datetime
    type: str
    payload: dict[str, Any]


class IncidentDetail(IncidentSummary):
    alerts: list[AlertView]
    events: list[EventView]


def _alert_counts(
    session: Session, incident_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    if not incident_ids:
        return {}
    rows = session.execute(
        select(
            Alert.incident_id,
            func.count().filter(Alert.status == "firing"),
            func.count(),
        )
        .where(Alert.incident_id.in_(incident_ids))
        .group_by(Alert.incident_id)
    )
    return {iid: (firing, total) for iid, firing, total in rows if iid is not None}


def summarize(incident: Incident, counts: tuple[int, int]) -> IncidentSummary:
    return IncidentSummary(
        id=incident.id,
        title=incident.title,
        status=incident.status,
        severity=incident.severity,
        services=list(incident.services),
        opened_at=incident.opened_at,
        updated_at=incident.updated_at,
        resolved_at=incident.resolved_at,
        alerts_firing=counts[0],
        alerts_total=counts[1],
    )


def list_incidents(session: Session, status: str | None, limit: int) -> list[IncidentSummary]:
    query = select(Incident).order_by(Incident.opened_at.desc()).limit(limit)
    if status == "active":
        query = query.where(Incident.status.not_in(CLOSED_STATUSES))
    elif status:
        query = query.where(Incident.status == status)
    incidents = list(session.scalars(query))
    counts = _alert_counts(session, [i.id for i in incidents])
    return [summarize(i, counts.get(i.id, (0, 0))) for i in incidents]


def get_summary(session: Session, incident_id: uuid.UUID) -> IncidentSummary | None:
    incident = session.get(Incident, incident_id)
    if incident is None:
        return None
    return summarize(incident, _alert_counts(session, [incident_id]).get(incident_id, (0, 0)))


def events_after(
    session: Session, incident_id: uuid.UUID, after_id: int, limit: int = 500
) -> list[EventView]:
    rows = session.scalars(
        select(IncidentEvent)
        .where(IncidentEvent.incident_id == incident_id, IncidentEvent.id > after_id)
        .order_by(IncidentEvent.id)
        .limit(limit)
    )
    return [EventView(id=e.id, ts=e.ts, type=e.type, payload=e.payload) for e in rows]


def get_detail(session: Session, incident_id: uuid.UUID) -> IncidentDetail | None:
    summary = get_summary(session, incident_id)
    if summary is None:
        return None
    alerts = session.scalars(
        select(Alert).where(Alert.incident_id == incident_id).order_by(Alert.starts_at)
    )
    return IncidentDetail(
        **summary.model_dump(),
        alerts=[
            AlertView(
                id=a.id,
                alertname=a.alertname,
                service=a.service,
                severity=a.severity,
                status=a.status,
                summary=a.summary,
                starts_at=a.starts_at,
                ends_at=a.ends_at,
                labels=a.labels,
            )
            for a in alerts
        ],
        events=events_after(session, incident_id, 0),
    )
