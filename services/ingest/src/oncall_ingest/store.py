"""Persist alerts and publish state changes.

Write the row first, publish second, then record what was published. If publishing
fails, the webhook returns 5xx, Alertmanager retries, and the retry publishes again
because ``published_status`` still differs from ``status``. The queue's deduplication
id absorbs the rare case where a publish succeeded but recording it did not.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from oncall_common.db.models import Alert
from oncall_common.db.session import transaction
from oncall_common.queue import QueueClient
from oncall_common.schemas import AlertMessage, dump
from oncall_ingest.alertmanager import NormalizedAlert


def upsert_alert(session: Session, alert: NormalizedAlert) -> Alert:
    now = datetime.now(UTC)
    stmt = insert(Alert).values(
        id=uuid.uuid4(),
        fingerprint=alert.fingerprint,
        alertname=alert.alertname,
        service=alert.service,
        severity=alert.severity,
        status=alert.status,
        summary=alert.summary,
        labels=alert.labels,
        annotations=alert.annotations,
        generator_url=alert.generator_url,
        starts_at=alert.starts_at,
        ends_at=alert.ends_at,
        first_received_at=now,
        last_received_at=now,
    )
    stmt = stmt.on_conflict_do_update(
        constraint="alerts_fingerprint_starts_at_key",
        set_={
            "status": stmt.excluded.status,
            "ends_at": stmt.excluded.ends_at,
            "annotations": stmt.excluded.annotations,
            "summary": stmt.excluded.summary,
            "last_received_at": now,
        },
    ).returning(Alert)
    return session.scalars(stmt).one()


def ingest_alerts(
    factory: sessionmaker[Session],
    queue: QueueClient,
    queue_name: str,
    alerts: list[NormalizedAlert],
) -> int:
    """Store every alert and publish the ones whose state changed. Returns publishes."""
    published = 0
    for alert in alerts:
        with transaction(factory) as session:
            row = upsert_alert(session, alert)
            needs_publish = row.published_status != row.status
            snapshot = AlertMessage(
                alert_id=row.id,
                fingerprint=row.fingerprint,
                alertname=row.alertname,
                service=row.service,
                severity=row.severity,
                status=row.status,  # pyright: ignore[reportArgumentType]
                starts_at=row.starts_at,
                ends_at=row.ends_at,
                received_at=row.last_received_at,
            )
        if not needs_publish:
            continue
        queue.send(
            queue_name, dump(snapshot), group_id=snapshot.service, dedup_id=snapshot.dedup_id()
        )
        with transaction(factory) as session:
            session.execute(
                update(Alert)
                .where(Alert.id == snapshot.alert_id, Alert.status == snapshot.status)
                .values(published_status=snapshot.status)
            )
        published += 1
    return published
