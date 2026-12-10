"""Correlator worker: consumes alerts.fifo, writes incidents, enqueues investigations."""

import signal
import threading
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from pydantic import Field
from sqlalchemy.orm import Session, sessionmaker

from oncall_common import DataPlaneSettings, configure_logging, configure_telemetry
from oncall_common.db.models import CLOSED_STATUSES, Incident
from oncall_common.db.session import build_engine, build_session_factory, transaction
from oncall_common.queue import QueueClient, ReceivedMessage, SqsQueueClient, consume
from oncall_common.schemas import AgentTask, AlertMessage, dump
from oncall_correlator.correlate import correlate

log = structlog.get_logger(__name__)


class CorrelatorSettings(DataPlaneSettings):
    service_name: str = "correlator"
    correlation_window_s: int = Field(default=300, description="Neighbour-grouping window")


def enqueue_start_if_needed(
    factory: sessionmaker[Session], queue: QueueClient, queue_name: str, incident_id: uuid.UUID
) -> bool:
    """Publish the incident's start task exactly once, even across redeliveries."""
    with factory() as session:
        incident = session.get(Incident, incident_id)
        if (
            incident is None
            or incident.start_enqueued_at is not None
            or incident.status in CLOSED_STATUSES
        ):
            return False
        task = AgentTask(type="start", incident_id=incident.id, thread_id=incident.thread_id)
    queue.send(queue_name, dump(task), group_id=str(incident_id), dedup_id=task.dedup_id())
    with transaction(factory) as session:
        incident = session.get(Incident, incident_id, with_for_update=True)
        if incident is not None and incident.start_enqueued_at is None:
            incident.start_enqueued_at = datetime.now(UTC)
    return True


def build_handler(factory: sessionmaker[Session], queue: QueueClient, settings: CorrelatorSettings):
    window = timedelta(seconds=settings.correlation_window_s)

    def handle(message: ReceivedMessage) -> None:
        alert = AlertMessage.model_validate_json(message.body)
        with transaction(factory) as session:
            outcome = correlate(session, alert, window)
        if outcome.incident_id is not None:
            enqueue_start_if_needed(factory, queue, settings.agent_tasks_queue, outcome.incident_id)
        log.info(
            "alert_correlated",
            alert_id=str(alert.alert_id),
            service=alert.service,
            status=alert.status,
            incident_id=str(outcome.incident_id) if outcome.incident_id else None,
            opened=outcome.opened,
        )

    return handle


def main() -> None:
    settings = CorrelatorSettings()
    configure_logging(settings)
    configure_telemetry(settings)
    factory = build_session_factory(build_engine(settings.database_url))
    queue = SqsQueueClient(settings.queue_endpoint, settings.queue_region)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("correlator_started", queue=settings.alerts_queue)
    consume(queue, settings.alerts_queue, build_handler(factory, queue, settings), stop)
    log.info("correlator_stopped")


if __name__ == "__main__":
    main()
