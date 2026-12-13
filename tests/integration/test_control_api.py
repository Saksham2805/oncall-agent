import json
import threading
import time
import uuid
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from oncall_common.approvals import verify_approval
from oncall_common.db.incidents import append_event
from oncall_common.db.models import Incident
from oncall_common.db.session import transaction
from oncall_common.queue import SqsQueueClient
from oncall_common.schemas import AgentTask
from oncall_control_api.app import ControlApiSettings, create_app


def make_incident(
    factory: sessionmaker[Session], title: str = "payment errors", status: str = "open"
) -> uuid.UUID:
    with transaction(factory) as session:
        incident = Incident(
            id=uuid.uuid4(), title=title, status=status, severity="critical",
            services=["payment"], thread_id=uuid.uuid4(),
        )  # fmt: skip
        session.add(incident)
        session.flush()
        append_event(session, incident.id, "incident_opened", {"service": "payment"})
        return incident.id


def build_app(database_url: str) -> FastAPI:
    settings = ControlApiSettings(database_url=database_url, log_json=False, sse_heartbeat_s=0.3)
    return create_app(settings)


def client_for(database_url: str) -> TestClient:
    return TestClient(build_app(database_url))


def test_list_filter_and_detail(
    database_url: str, factory: sessionmaker[Session], h: SimpleNamespace
) -> None:
    active = make_incident(factory, "payment errors")
    make_incident(factory, "old outage", status="resolved")
    with client_for(database_url) as client:
        all_ = client.get("/api/incidents").json()
        only_active = client.get("/api/incidents", params={"status": "active"}).json()
        detail = client.get(f"/api/incidents/{active}").json()
        missing = client.get(f"/api/incidents/{uuid.uuid4()}")

    assert len(all_) == 2
    assert [i["id"] for i in only_active] == [str(active)]
    assert detail["title"] == "payment errors"
    assert [e["type"] for e in detail["events"]] == ["incident_opened"]
    assert missing.status_code == 404


def read_sse(lines, until, timeout_s: float = 15) -> list[tuple[str, dict]]:
    """Collect (event, data) pairs until ``until(events)`` is true. Heartbeats keep it moving."""
    events: list[tuple[str, dict]] = []
    current: str | None = None
    deadline = time.monotonic() + timeout_s
    for line in lines:
        if time.monotonic() > deadline:
            break
        if line.startswith("event: "):
            current = line[len("event: ") :]
        elif line.startswith("data: ") and current:
            events.append((current, json.loads(line[len("data: ") :])))
            current = None
            if until(events):
                break
    return events


def test_incident_stream_replays_then_delivers_live_events(
    database_url: str, factory: sessionmaker[Session], h: SimpleNamespace
) -> None:
    incident_id = make_incident(factory)
    app = build_app(database_url)
    with TestClient(app) as client:
        deadline = time.monotonic() + 10
        while not app.state.broadcaster.connected.is_set() and time.monotonic() < deadline:
            time.sleep(0.1)

        def add_event_later() -> None:
            time.sleep(1.0)
            with transaction(factory) as session:
                append_event(session, incident_id, "investigation_finished", {"summary": "done"})

        threading.Thread(target=add_event_later, daemon=True).start()
        with client.stream("GET", f"/api/incidents/{incident_id}/stream") as response:
            assert response.headers["content-type"].startswith("text/event-stream")
            events = read_sse(
                response.iter_lines(),
                until=lambda evs: any(
                    e == "timeline" and d["type"] == "investigation_finished" for e, d in evs
                ),
            )

    kinds = [(e, d.get("type")) for e, d in events]
    assert kinds[0][0] == "incident"  # snapshot first
    assert ("timeline", "incident_opened") in kinds  # replayed history
    assert ("timeline", "investigation_finished") in kinds  # delivered live


def propose_action(factory: sessionmaker[Session], incident_id: uuid.UUID) -> None:
    with transaction(factory) as session:
        append_event(
            session,
            incident_id,
            "action_proposed",
            {
                "status": "proposed",
                "action": "set_feature_flag",
                "arguments": {"flag": "paymentFailure", "variant": "off"},
            },
        )


def test_approving_mints_a_token_and_enqueues_a_resume_task(
    database_url: str,
    factory: sessionmaker[Session],
    queue_endpoint: str,
    queue: SqsQueueClient,
    h: SimpleNamespace,
) -> None:
    secret = "x" * 32
    incident_id = make_incident(factory, status="awaiting_approval")
    propose_action(factory, incident_id)
    settings = ControlApiSettings(
        database_url=database_url, log_json=False, queue_endpoint=queue_endpoint,
        approval_secret=secret,
    )  # fmt: skip
    with TestClient(create_app(settings)) as client:
        response = client.post(
            f"/api/incidents/{incident_id}/decision", json={"action": "approve", "actor": "ops"}
        )
    assert response.status_code == 202

    tasks = h.drain(queue, "agent-tasks.fifo", expect=1, timeout_s=3)
    task = AgentTask.model_validate_json(tasks[0].body)
    assert task.type == "resume"
    assert task.incident_id == incident_id
    assert task.resume_payload is not None
    assert task.resume_payload["action"] == "approve"
    claims = verify_approval(
        secret,
        task.resume_payload["approval_token"],
        "set_feature_flag",
        {"flag": "paymentFailure", "variant": "off"},
    )
    assert claims["sub"] == "ops"


def test_rejecting_enqueues_a_resume_task_without_a_token(
    database_url: str,
    factory: sessionmaker[Session],
    queue_endpoint: str,
    queue: SqsQueueClient,
    h: SimpleNamespace,
) -> None:
    incident_id = make_incident(factory, status="awaiting_approval")
    propose_action(factory, incident_id)
    settings = ControlApiSettings(
        database_url=database_url, log_json=False, queue_endpoint=queue_endpoint
    )
    with TestClient(create_app(settings)) as client:
        response = client.post(
            f"/api/incidents/{incident_id}/decision",
            json={"action": "reject", "actor": "ops", "reason": "not now"},
        )
    assert response.status_code == 202
    task = AgentTask.model_validate_json(
        h.drain(queue, "agent-tasks.fifo", expect=1, timeout_s=3)[0].body
    )
    assert task.resume_payload == {"action": "reject", "reason": "not now"}


def test_asking_enqueues_a_followup_task(
    database_url: str,
    factory: sessionmaker[Session],
    queue_endpoint: str,
    queue: SqsQueueClient,
    h: SimpleNamespace,
) -> None:
    incident_id = make_incident(factory, status="awaiting_approval")
    propose_action(factory, incident_id)
    settings = ControlApiSettings(
        database_url=database_url, log_json=False, queue_endpoint=queue_endpoint
    )
    with TestClient(create_app(settings)) as client:
        response = client.post(
            f"/api/incidents/{incident_id}/decision",
            json={"action": "ask", "actor": "ops", "question": "what about checkout?"},
        )
    assert response.status_code == 202
    task = AgentTask.model_validate_json(
        h.drain(queue, "agent-tasks.fifo", expect=1, timeout_s=3)[0].body
    )
    assert task.type == "followup"
    assert task.question == "what about checkout?"


def test_decision_conflicts_when_not_awaiting_approval(
    database_url: str, factory: sessionmaker[Session]
) -> None:
    incident_id = make_incident(factory, status="open")
    with client_for(database_url) as client:
        response = client.post(
            f"/api/incidents/{incident_id}/decision", json={"action": "approve", "actor": "ops"}
        )
    assert response.status_code == 409


def test_decision_404s_for_an_unknown_incident(database_url: str) -> None:
    with client_for(database_url) as client:
        response = client.post(
            f"/api/incidents/{uuid.uuid4()}/decision", json={"action": "approve", "actor": "ops"}
        )
    assert response.status_code == 404
