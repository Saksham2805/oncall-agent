from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from oncall_common.db.models import Alert
from oncall_common.queue import SqsQueueClient
from oncall_common.schemas import AlertMessage
from oncall_ingest.app import IngestSettings, create_app

TOKEN = "test-token"


def make_client(database_url: str, queue: Any, token: str | None = TOKEN) -> TestClient:
    settings = IngestSettings(database_url=database_url, webhook_token=token, log_json=False)
    return TestClient(create_app(settings, queue=queue))


def auth() -> dict[str, str]:
    return {"authorization": f"Bearer {TOKEN}"}


def test_firing_alert_is_stored_and_published_once(
    database_url: str, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    client = make_client(database_url, queue)
    body = h.webhook(h.alert("ServiceErrorRateHigh", "payment"))

    first = client.post("/alertmanager", json=body, headers=auth())
    repeat = client.post("/alertmanager", json=body, headers=auth())  # Alertmanager re-send

    assert first.status_code == 202
    assert first.json() == {"received": 1, "published": 1}
    assert repeat.json() == {"received": 1, "published": 0}
    messages = h.drain(queue, "alerts.fifo", expect=1)
    assert len(messages) == 1
    published = AlertMessage.model_validate_json(messages[0].body)
    assert (published.service, published.status) == ("payment", "firing")
    with factory() as session:
        rows = session.scalars(select(Alert)).all()
    assert len(rows) == 1
    assert rows[0].published_status == "firing"


def test_resolution_publishes_a_second_message(
    database_url: str, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    client = make_client(database_url, queue)
    client.post("/alertmanager", json=h.webhook(h.alert("X", "cart")), headers=auth())
    resolved = client.post(
        "/alertmanager", json=h.webhook(h.alert("X", "cart", status="resolved")), headers=auth()
    )

    assert resolved.json()["published"] == 1
    statuses = [
        AlertMessage.model_validate_json(m.body).status
        for m in h.drain(queue, "alerts.fifo", expect=2)
    ]
    assert statuses == ["firing", "resolved"]
    with factory() as session:
        alert = session.scalars(select(Alert)).one()
    assert alert.status == "resolved"
    assert alert.ends_at is not None


def test_missing_or_wrong_token_is_rejected(
    database_url: str, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    client = make_client(database_url, queue)
    body = h.webhook(h.alert("X", "cart"))
    assert client.post("/alertmanager", json=body).status_code == 401
    assert (
        client.post(
            "/alertmanager", json=body, headers={"authorization": "Bearer nope"}
        ).status_code
        == 401
    )
    with factory() as session:
        assert session.scalars(select(Alert)).all() == []


class FlakyQueue:
    """Fails the first send, then delegates: models a queue outage during a webhook."""

    def __init__(self, inner: SqsQueueClient) -> None:
        self.inner = inner
        self.failures_left = 1

    def send(self, queue: str, body: str, group_id: str, dedup_id: str) -> None:
        if self.failures_left:
            self.failures_left -= 1
            raise ConnectionError("queue unavailable")
        self.inner.send(queue, body, group_id, dedup_id)

    def receive(self, *a: Any, **k: Any) -> Any:
        return self.inner.receive(*a, **k)

    def delete(self, *a: Any, **k: Any) -> None:
        self.inner.delete(*a, **k)


def test_publish_failure_returns_503_and_the_retry_publishes(
    database_url: str, factory: sessionmaker[Session], queue: SqsQueueClient, h: SimpleNamespace
) -> None:
    client = make_client(database_url, FlakyQueue(queue))
    body = h.webhook(h.alert("ServiceErrorRateHigh", "payment"))

    failed = client.post("/alertmanager", json=body, headers=auth())
    retried = client.post("/alertmanager", json=body, headers=auth())

    assert failed.status_code == 503
    assert retried.json()["published"] == 1
    assert len(h.drain(queue, "alerts.fifo", expect=1)) == 1
