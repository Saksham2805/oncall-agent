"""ingest -> alerts.fifo -> correlator -> agent-tasks.fifo -> dispatcher -> agent, on real infra."""

import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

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

    agent = TestClient(
        create_agent(AgentSettings(database_url=database_url, log_json=False, mode="stub"))
    )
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


def test_a_later_alert_merges_two_incidents_it_bridges(
    ingest: TestClient, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    """frontend-proxy -> frontend -> checkout -> cart is a 3-hop call chain. When cart's
    pods crash, checkout joins cart's incident (1 hop), but frontend-proxy's alert arrives
    before frontend's own alert does, so frontend-proxy (2 hops from cart) opens a second
    incident. Once frontend's alert arrives, it is 1 hop from both and should merge the
    newer incident into the (older) cart incident."""
    start = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    def post(service: str, offset_s: int, status: str = "firing") -> None:
        alert = h.alert("X", service, status=status, starts_at=start + timedelta(seconds=offset_s))
        assert ingest.post("/alertmanager", json=h.webhook(alert)).status_code == 202
        correlate_all(factory, queue, h, expect=1)

    post("cart", 0)
    with factory() as session:
        (cart_incident,) = session.scalars(select(Incident)).all()
    assert cart_incident.services == ["cart"]

    post("checkout", 30)
    with factory() as session:
        (incident,) = session.scalars(select(Incident)).all()
    assert sorted(incident.services) == ["cart", "checkout"]

    post("frontend-proxy", 60)  # 2 hops from cart/checkout: no overlap, opens a second incident
    with factory() as session:
        incidents = list(session.scalars(select(Incident)))
    assert len(incidents) == 2
    fp_incident_id = next(i.id for i in incidents if i.id != cart_incident.id)
    assert next(i for i in incidents if i.id == fp_incident_id).services == ["frontend-proxy"]

    post("frontend", 90)  # 1 hop from both groups: bridges and merges them

    with factory() as session:
        survivor = session.get(Incident, cart_incident.id)
        absorbed = session.get(Incident, fp_incident_id)
        alerts_by_service = {a.service: a.incident_id for a in session.scalars(select(Alert))}
        survivor_events = list(
            session.scalars(
                select(IncidentEvent)
                .where(IncidentEvent.incident_id == cart_incident.id)
                .order_by(IncidentEvent.id)
            )
        )
        absorbed_events = list(
            session.scalars(
                select(IncidentEvent)
                .where(IncidentEvent.incident_id == fp_incident_id)
                .order_by(IncidentEvent.id)
            )
        )

    assert survivor is not None and sorted(survivor.services) == [
        "cart",
        "checkout",
        "frontend",
        "frontend-proxy",
    ]
    assert absorbed is not None and absorbed.status == "merged"
    assert alerts_by_service["frontend-proxy"] == cart_incident.id  # moved to the survivor
    merge_events = [e for e in survivor_events if e.type == "incident_merged"]
    assert len(merge_events) == 1
    assert merge_events[0].payload == {
        "absorbed_incident_id": str(fp_incident_id),
        "absorbed_services": ["frontend-proxy"],
    }
    assert [e.type for e in absorbed_events[-2:]] == ["merged_into_incident", "status_changed"]
    assert absorbed_events[-2].payload == {"survivor_incident_id": str(cart_incident.id)}
    assert absorbed_events[-1].payload["to"] == "merged"

    post(
        "frontend-proxy", 60, status="resolved"
    )  # resolves the same alert row; now owned by the survivor
    with factory() as session:
        survivor_events = list(
            session.scalars(
                select(IncidentEvent)
                .where(IncidentEvent.incident_id == cart_incident.id)
                .order_by(IncidentEvent.id)
            )
        )
    assert any(
        e.type == "alert_resolved" and e.payload["service"] == "frontend-proxy"
        for e in survivor_events
    )


def test_merged_incidents_are_excluded_from_active_lists_and_similar_incident_search(
    ingest: TestClient, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    from oncall_control_api.views import list_incidents
    from oncall_tools.deps import Deps
    from oncall_tools.knowledge import search_similar_incidents

    start = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    def post(service: str, offset_s: int) -> None:
        alert = h.alert("X", service, starts_at=start + timedelta(seconds=offset_s))
        ingest.post("/alertmanager", json=h.webhook(alert))
        correlate_all(factory, queue, h, expect=1)

    post("cart", 0)
    post("checkout", 30)
    post("frontend-proxy", 60)
    post("frontend", 90)  # merges the frontend-proxy incident into the cart one

    with factory() as session:
        statuses = {
            i.services[0] if i.services == ["frontend-proxy"] else "cart": i.status
            for i in session.scalars(select(Incident))
        }
        assert statuses["cart"] != "merged"
        active = {i.id for i in list_incidents(session, status="active", limit=100)}
        merged_id = next(i.id for i in session.scalars(select(Incident)) if i.status == "merged")
        assert merged_id not in active  # excluded even though its own alerts never resolved

        # search_similar_incidents only touches deps.sessions; the rest are unused here.
        unused = cast(Any, None)
        deps = Deps(
            prom=unused,
            loki=unused,
            tempo=unused,
            kube=unused,
            sessions=factory,
            namespace="otel-demo",
        )
        similar = search_similar_incidents(deps, "frontend-proxy")
        assert (
            similar["incidents"] == []
        )  # the merged incident itself is not a useful "past incident"


def test_similar_incidents_include_a_postmortem_excerpt(factory: sessionmaker[Session]) -> None:
    import uuid

    from oncall_common.db.models import Document
    from oncall_common.db.session import transaction
    from oncall_tools.deps import Deps
    from oncall_tools.knowledge import search_similar_incidents

    with transaction(factory) as session:
        incident = Incident(
            id=uuid.uuid4(), title="payment errors", status="resolved", severity="critical",
            services=["payment"], thread_id=uuid.uuid4(), resolved_at=datetime.now(UTC),
        )  # fmt: skip
        session.add(incident)
        session.flush()
        session.add(
            Document(
                kind="postmortem",
                slug=f"incident-{incident.id}",
                title="Postmortem",
                services=["payment"],
                body="Root cause: flag reverted. Prevent: add a canary check.",
            )
        )
        incident_id = incident.id

    unused = cast(Any, None)
    deps = Deps(
        prom=unused, loki=unused, tempo=unused, kube=unused, sessions=factory, namespace="otel-demo"
    )  # fmt: skip
    result = search_similar_incidents(deps, "payment")
    match = next(i for i in result["incidents"] if i["id"] == str(incident_id))
    assert match["postmortem_excerpt"].startswith("Root cause: flag reverted")


def test_the_agent_is_told_to_stop_when_alerts_resolve_or_the_incident_is_merged(
    ingest: TestClient, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    """A flapping alert: it fires, the agent starts, and it resolves a second later. While
    the agent investigates, the correlator cannot close the incident; the agent has to see
    it between steps and stop."""
    import asyncio
    import uuid

    from oncall_agent.recorder import Recorder
    from oncall_common.db.incidents import set_status
    from oncall_correlator.correlate import merge_incident

    start = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    def post(service: str, offset_s: int, status: str = "firing") -> None:
        alert = h.alert("X", service, status=status, starts_at=start + timedelta(seconds=offset_s))
        ingest.post("/alertmanager", json=h.webhook(alert))
        correlate_all(factory, queue, h, expect=1)

    def stop_reason(incident_id: uuid.UUID) -> str | None:
        return asyncio.run(Recorder(factory, incident_id, uuid.uuid4()).stop_reason())

    post("frontend-proxy", 0)
    with factory() as session:
        (incident,) = session.scalars(select(Incident)).all()
        set_status(session, incident, "investigating", "investigation started")
        session.commit()
    assert stop_reason(incident.id) is None  # still firing: carry on

    post("frontend-proxy", 0, status="resolved")
    with factory() as session:
        current = session.get(Incident, incident.id)
        assert current is not None and current.status == "investigating"  # not auto-resolved
    assert stop_reason(incident.id) == "all alerts resolved during the investigation"

    post("cart", 30)  # 3 hops from frontend-proxy: its own incident, still firing
    with factory() as session:
        cart = next(i for i in session.scalars(select(Incident)) if i.services == ["cart"])
        set_status(session, cart, "investigating", "investigation started")
        survivor = Incident(title="older", severity="critical", services=["checkout"])
        session.add(survivor)
        session.flush()
        # What the correlator does when a later alert bridges the two.
        merge_incident(session, survivor, cart)
        session.commit()
    # Its alerts now belong to the survivor, which gets investigated instead.
    assert stop_reason(cart.id) == "incident was merged during the investigation"
