"""Fixtures backed by real Postgres (pgvector) and ElasticMQ containers.

Containers start once per session; every test starts from empty tables (the service
catalog is kept) and purged queues.
"""

import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")  # avoid an extra image pull

import boto3
import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer

from oncall_common.db.catalog import seed_catalog
from oncall_common.db.cli import alembic_config
from oncall_common.db.session import build_engine, build_session_factory, transaction
from oncall_common.queue import SqsQueueClient

PG_IMAGE = "pgvector/pgvector:0.8.7-pg16-trixie"
MQ_IMAGE = "softwaremill/elasticmq-native:1.7.1"
MQ_CONF = Path(__file__).with_name("elasticmq-test.conf")
QUEUES = ("alerts.fifo", "alerts-dlq.fifo", "agent-tasks.fifo", "agent-tasks-dlq.fifo")


def docker_available() -> bool:
    try:
        import docker

        docker.from_env().ping()
        return True
    except Exception:
        return False


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    here = Path(__file__).parent
    skip = None if docker_available() else pytest.mark.skip(reason="docker is not available")
    for item in items:
        if here in Path(str(item.fspath)).parents:
            item.add_marker(pytest.mark.integration)
            if skip is not None:
                item.add_marker(skip)


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    from alembic import command

    with PostgresContainer(
        PG_IMAGE, username="oncall", password="oncall", dbname="oncall", driver="psycopg"
    ) as pg:
        url = pg.get_connection_url()
        command.upgrade(alembic_config(url), "head")
        yield url


@pytest.fixture(scope="session")
def engine(database_url: str) -> Iterator[Engine]:
    engine = build_engine(database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def factory(engine: Engine) -> Iterator[sessionmaker[Session]]:
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE incidents, alerts, incident_events, investigations, changes, "
                "tool_calls, documents, chunks"
            )
        )
    factory = build_session_factory(engine)
    with transaction(factory) as session:
        seed_catalog(session)
    yield factory


@pytest.fixture(scope="session")
def queue_endpoint() -> Iterator[str]:
    container = (
        DockerContainer(MQ_IMAGE)
        .with_volume_mapping(str(MQ_CONF), "/opt/elasticmq.conf", "ro")
        .with_exposed_ports(9324)
    )
    with container:
        endpoint = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(9324)}"
        client = raw_sqs(endpoint)
        deadline = time.monotonic() + 60
        while True:
            try:
                client.get_queue_url(QueueName="alerts.fifo")
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        yield endpoint


def raw_sqs(endpoint: str) -> Any:
    return boto3.client(
        "sqs",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="local",
        aws_secret_access_key="local",
    )


@pytest.fixture
def sqs(queue_endpoint: str) -> Any:
    client = raw_sqs(queue_endpoint)
    for name in QUEUES:
        client.purge_queue(QueueUrl=client.get_queue_url(QueueName=name)["QueueUrl"])
    return client


@pytest.fixture
def queue(queue_endpoint: str, sqs: Any) -> SqsQueueClient:
    return SqsQueueClient(queue_endpoint, "us-east-1")


def drain(
    client: SqsQueueClient, name: str, expect: int | None = None, timeout_s: float = 10
) -> list:
    """Receive and delete everything currently on a queue."""
    received = []
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        batch = client.receive(name, max_messages=10, wait_s=1)
        for message in batch:
            client.delete(name, message.receipt_handle)
        received.extend(batch)
        if expect is not None and len(received) >= expect:
            break
        if expect is None and not batch:
            break
    return received


def webhook_alert(
    alertname: str,
    service: str,
    status: str = "firing",
    starts_at: datetime | None = None,
    severity: str = "critical",
    **labels: str,
) -> dict[str, Any]:
    starts = starts_at or datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    return {
        "status": status,
        "labels": {"alertname": alertname, "service_name": service, "severity": severity, **labels},
        "annotations": {"summary": f"{alertname} on {service}"},
        "startsAt": starts.isoformat().replace("+00:00", "Z"),
        "endsAt": (starts + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
        if status == "resolved"
        else "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus/graph",
    }


def webhook(*alerts: dict[str, Any]) -> dict[str, Any]:
    status = "firing" if any(a["status"] == "firing" for a in alerts) else "resolved"
    return {"version": "4", "status": status, "receiver": "oncall-agent", "alerts": list(alerts)}


@pytest.fixture
def h() -> SimpleNamespace:
    """Helpers for building webhook payloads and draining queues."""
    return SimpleNamespace(alert=webhook_alert, webhook=webhook, drain=drain)
