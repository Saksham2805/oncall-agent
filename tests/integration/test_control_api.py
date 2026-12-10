import json
import threading
import time
import uuid
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from oncall_common.db.incidents import append_event
from oncall_common.db.models import Incident
from oncall_common.db.session import transaction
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
