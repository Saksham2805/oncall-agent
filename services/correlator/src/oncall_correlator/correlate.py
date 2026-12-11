"""Correlation rules.

A firing alert joins an open incident when the incident already covers the alert's
service, or covers a service one call away and saw an alert within the window.
Otherwise it opens a new incident.

A later alert can turn out to be one call away from *two* open incidents at once -
a longer cascade whose middle service alerted after the ends did. When that happens the
incidents are the same fault seen from two sides, so the newer one is merged into the
older: its alerts move to the survivor and it is closed with status "merged", a status
distinct from "resolved" (nothing cleared; the fault just has one record now).

Correlation runs under one transaction-scoped advisory lock, so two consumers can never
open two incidents for the same fault, or merge the same pair twice.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import any_, literal, select, text, update
from sqlalchemy.orm import Session

from oncall_common.db.catalog import load_graph, neighbours
from oncall_common.db.incidents import (
    append_event,
    count_firing_alerts,
    resolve_if_clear,
    set_status,
)
from oncall_common.db.models import CLOSED_STATUSES, SEVERITY_RANK, Alert, Incident
from oncall_common.schemas import AlertMessage

LOCK_KEY = "oncall-correlator"


@dataclass(frozen=True)
class Outcome:
    incident_id: uuid.UUID | None
    opened: bool


def build_title(alert: Alert) -> str:
    return alert.summary or f"{alert.alertname} on {alert.service}"


def max_severity(a: str, b: str) -> str:
    return a if SEVERITY_RANK.get(a, 1) >= SEVERITY_RANK.get(b, 1) else b


def find_overlapping_incidents(
    session: Session, service: str, related: set[str], window: timedelta
) -> list[Incident]:
    """Every open incident this alert could belong to, oldest first.

    Zero: open a new incident. One: attach to it. More than one: the alert bridges
    incidents that a shorter-range check could not connect; the caller merges the rest
    into the oldest (index 0) before attaching.
    """
    cutoff = datetime.now(UTC) - window
    return list(
        session.scalars(
            select(Incident)
            .where(
                Incident.status.not_in(CLOSED_STATUSES),
                Incident.services.overlap(sorted(related)),
                (literal(service) == any_(Incident.services)) | (Incident.last_alert_at >= cutoff),
            )
            .order_by(Incident.opened_at.asc())
            .with_for_update()
        )
    )


def merge_incident(session: Session, survivor: Incident, absorbed: Incident) -> None:
    """Fold ``absorbed`` into ``survivor``: move its alerts, union their services and
    severity, and close it as "merged" rather than "resolved" since its alerts never
    cleared, they just belong to the survivor now."""
    session.execute(
        update(Alert).where(Alert.incident_id == absorbed.id).values(incident_id=survivor.id)
    )
    new_services = [s for s in absorbed.services if s not in survivor.services]
    if new_services:
        survivor.services = [*survivor.services, *new_services]
    survivor.severity = max_severity(survivor.severity, absorbed.severity)
    survivor.last_alert_at = max(survivor.last_alert_at, absorbed.last_alert_at)
    append_event(
        session,
        survivor.id,
        "incident_merged",
        {"absorbed_incident_id": str(absorbed.id), "absorbed_services": list(absorbed.services)},
    )
    append_event(
        session, absorbed.id, "merged_into_incident", {"survivor_incident_id": str(survivor.id)}
    )
    set_status(session, absorbed, "merged", f"merged into incident {survivor.id}")


def correlate(session: Session, message: AlertMessage, window: timedelta) -> Outcome:
    session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": LOCK_KEY})
    alert = session.get(Alert, message.alert_id, with_for_update=True)
    if alert is None:
        # The row is written before the message is published, so this means the alert was
        # deleted; nothing to correlate.
        return Outcome(None, opened=False)
    # The message is a snapshot; the row holds the latest state. Act on the row so a
    # delayed "firing" message cannot reopen an alert that has since resolved.
    if alert.status == "resolved":
        return _handle_resolved(session, alert)
    return _handle_firing(session, alert, window)


def _handle_firing(session: Session, alert: Alert, window: timedelta) -> Outcome:
    now = datetime.now(UTC)
    if alert.incident_id is not None:
        incident = session.get(Incident, alert.incident_id, with_for_update=True)
        if incident is not None and incident.status not in CLOSED_STATUSES:
            incident.last_alert_at = now
            return Outcome(incident.id, opened=False)

    related = neighbours(load_graph(session), alert.service) | {alert.service}
    matches = find_overlapping_incidents(session, alert.service, related, window)
    opened = not matches

    if not matches:
        incident = Incident(
            id=uuid.uuid4(),
            title=build_title(alert),
            status="open",
            severity=alert.severity,
            services=[alert.service],
            thread_id=uuid.uuid4(),
            last_alert_at=now,
        )
        session.add(incident)
        session.flush()
        append_event(
            session,
            incident.id,
            "incident_opened",
            {"service": alert.service, "title": incident.title},
        )
    else:
        incident, *absorbed = matches  # oldest first: the oldest survives any merge
        for other in absorbed:
            merge_incident(session, survivor=incident, absorbed=other)
        if alert.service not in incident.services:
            incident.services = [*incident.services, alert.service]
        incident.severity = max_severity(incident.severity, alert.severity)
        incident.last_alert_at = now

    alert.incident_id = incident.id
    append_event(
        session,
        incident.id,
        "alert_attached",
        {
            "alert_id": str(alert.id),
            "alertname": alert.alertname,
            "service": alert.service,
            "severity": alert.severity,
            "summary": alert.summary,
        },
    )
    return Outcome(incident.id, opened=opened)


def _handle_resolved(session: Session, alert: Alert) -> Outcome:
    if alert.incident_id is None:
        return Outcome(None, opened=False)
    incident = session.get(Incident, alert.incident_id, with_for_update=True)
    if incident is None:
        return Outcome(None, opened=False)
    append_event(
        session,
        incident.id,
        "alert_resolved",
        {"alert_id": str(alert.id), "alertname": alert.alertname, "service": alert.service},
    )
    if (
        not resolve_if_clear(session, incident)
        and incident.status not in CLOSED_STATUSES
        and count_firing_alerts(session, incident.id) == 0
    ):
        # The agent is mid-decision; it owns the transition, the timeline records the fact.
        append_event(session, incident.id, "all_alerts_resolved", {"status": incident.status})
    return Outcome(incident.id, opened=False)
