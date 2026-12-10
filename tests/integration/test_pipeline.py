"""ingest -> alerts.fifo -> correlator -> agent-tasks.fifo -> dispatcher -> agent, on real infra."""

import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from oncall_agent.server import AgentSettings
from oncall_agent.server import create_app as create_agent
from oncall_common.db.models import Alert, Incident, IncidentEvent, Investigation
from oncall_common.queue import SqsQueueClient, consume
from oncall_common.schemas import AgentTask
from oncall_correlator.main import CorrelatorSettings
from oncall_correlator.main import build_handler as correlator_handler
from oncall_dispatcher.main import DispatcherSettings
from oncall_dispatcher.main import build_handler as dispatcher_handler
from oncall_ingest.app import IngestSettings
from oncall_ingest.app import create_app as create_ingest


@pytest.fixture
def ingest(database_url: str, queue: SqsQueueClient) -> TestClient:
    return TestClient(
        create_ingest(IngestSettings(database_url=database_url, log_json=False), queue=queue)
    )


def correlate_all(
    factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace, expect: int
) -> None:
    handle = correlator_handler(factory, queue, CorrelatorSettings())
    handled = 0
    deadline = time.monotonic() + 30
    while handled < expect and time.monotonic() < deadline:
        for message in queue.receive("alerts.fifo", wait_s=1):
            handle(message)
            queue.delete("alerts.fifo", message.receipt_handle)
            handled += 1
    assert handled == expect


def storm(h: SimpleNamespace, status: str = "firing") -> list[dict]:
    """One payment fault as Alertmanager would report it: 30 alerts on 3 related services."""
    start = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    alerts = []
    for i in range(30):
        service = ("payment", "checkout", "frontend")[i % 3]
        alertname = ("ServiceErrorRateHigh", "ServiceLatencyP95High")[i % 2]
        alerts.append(
            h.alert(
                alertname,
                service,
                status=status,
                starts_at=start + timedelta(seconds=i),
                pod=f"{service}-{i}",
            )
        )
    return alerts


def test_alert_storm_from_one_fault_becomes_exactly_one_incident(
    ingest: TestClient, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    alerts = storm(h)
    for i in range(0, 30, 10):  # Alertmanager batches alerts per webhook call
        assert ingest.post("/alertmanager", json=h.webhook(*alerts[i : i + 10])).status_code == 202
    for i in range(0, 30, 10):  # and re-sends them
        ingest.post("/alertmanager", json=h.webhook(*alerts[i : i + 10]))

    correlate_all(factory, queue, h, expect=30)

    with factory() as session:
        incidents = session.scalars(select(Incident)).all()
        attached = session.scalars(
            select(IncidentEvent).where(IncidentEvent.type == "alert_attached")
        ).all()
    assert len(incidents) == 1
    assert sorted(incidents[0].services) == ["checkout", "frontend", "payment"]
    assert len(attached) == 30
    tasks = h.drain(queue, "agent-tasks.fifo", expect=1, timeout_s=3)
    assert len(tasks) == 1  # one investigation per incident, not per alert
    assert AgentTask.model_validate_json(tasks[0].body).incident_id == incidents[0].id


def test_unrelated_service_opens_a_separate_incident(
    ingest: TestClient, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    ingest.post("/alertmanager", json=h.webhook(h.alert("ServiceErrorRateHigh", "payment")))
    # accounting only talks to kafka; it shares no neighbour with payment.
    ingest.post("/alertmanager", json=h.webhook(h.alert("ServiceErrorRateHigh", "accounting")))
    correlate_all(factory, queue, h, expect=2)

    with factory() as session:
        services = sorted(tuple(i.services) for i in session.scalars(select(Incident)))
    assert services == [("accounting",), ("payment",)]


def test_redelivered_alert_message_is_idempotent(
    ingest: TestClient, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    ingest.post("/alertmanager", json=h.webhook(h.alert("X", "payment")))
    message = queue.receive("alerts.fifo", wait_s=2)[0]
    handle = correlator_handler(factory, queue, CorrelatorSettings())
    handle(message)
    handle(message)  # e.g. the worker crashed before deleting it

    with factory() as session:
        assert len(session.scalars(select(Incident)).all()) == 1
        events = session.scalars(select(IncidentEvent.type)).all()
    assert events.count("alert_attached") == 1
    assert len(h.drain(queue, "agent-tasks.fifo", expect=1, timeout_s=3)) == 1


def test_full_lifecycle_through_dispatcher_and_stub_agent(
    database_url: str,
    ingest: TestClient,
    factory: sessionmaker[Session],
    queue: SqsQueueClient,
    h: SimpleNamespace,
) -> None:
    ingest.post("/alertmanager", json=h.webhook(h.alert("ServiceErrorRateHigh", "payment")))
    correlate_all(factory, queue, h, expect=1)

    agent = TestClient(create_agent(AgentSettings(database_url=database_url, log_json=False)))
    dispatch = dispatcher_handler(agent, DispatcherSettings(agent_url="http://testserver"))
    task = queue.receive("agent-tasks.fifo", wait_s=2)[0]
    dispatch(task)
    dispatch(task)  # redelivery: the agent must not run twice

    with factory() as session:
        incident = session.scalars(select(Incident)).one()
        investigations = session.scalars(select(Investigation)).all()
    assert incident.status == "monitoring"
    assert len(investigations) == 1

    ingest.post(
        "/alertmanager",
        json=h.webhook(h.alert("ServiceErrorRateHigh", "payment", status="resolved")),
    )
    correlate_all(factory, queue, h, expect=1)

    with factory() as session:
        incident = session.scalars(select(Incident)).one()
        timeline = session.scalars(select(IncidentEvent.type).order_by(IncidentEvent.id)).all()
    assert incident.status == "resolved"
    assert incident.resolved_at is not None
    assert timeline == [
        "incident_opened",
        "alert_attached",
        "status_changed",  # open -> investigating
        "investigation_finished",
        "status_changed",  # investigating -> monitoring
        "alert_resolved",
        "status_changed",  # monitoring -> resolved
    ]


def test_poison_message_lands_in_the_dead_letter_queue(
    factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    queue.send("alerts.fifo", "{not json", group_id="poison", dedup_id="poison-1")
    stop = threading.Event()
    worker = threading.Thread(
        target=consume,
        args=(queue, "alerts.fifo", correlator_handler(factory, queue, CorrelatorSettings()), stop),
        kwargs={"wait_s": 1},
    )
    worker.start()
    try:
        dead = h.drain(queue, "alerts-dlq.fifo", expect=1, timeout_s=20)
    finally:
        stop.set()
        worker.join(timeout=10)

    assert [m.body for m in dead] == ["{not json"]
    with factory() as session:
        assert session.scalars(select(Alert)).all() == []
