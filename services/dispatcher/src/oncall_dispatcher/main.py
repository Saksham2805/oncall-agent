"""Dispatcher worker: consumes agent-tasks.fifo and invokes the agent.

The agent speaks the AgentCore Runtime contract (POST /invocations), so the same
dispatcher drives a local container now and AgentCore later. A task is acknowledged
only after the agent answers 2xx; otherwise it is retried and, after the queue's
maxReceiveCount, dead-lettered.
"""

import signal
import threading
from typing import Any, Protocol

import httpx
import structlog
from opentelemetry import propagate
from pydantic import Field

from oncall_common import DataPlaneSettings, configure_logging, configure_telemetry
from oncall_common.queue import ReceivedMessage, SqsQueueClient, consume
from oncall_common.schemas import AgentTask

log = structlog.get_logger(__name__)


class HttpResponse(Protocol):
    def raise_for_status(self) -> object: ...

    def json(self) -> Any: ...


class HttpClient(Protocol):
    """The slice of an HTTP client the dispatcher needs (httpx, or a test client)."""

    def post(
        self, url: str, *, content: str, headers: dict[str, str], timeout: float
    ) -> HttpResponse: ...


class DispatcherSettings(DataPlaneSettings):
    service_name: str = "dispatcher"
    agent_url: str = Field(default="http://localhost:8080", description="Agent base URL")
    agent_timeout_s: float = 900.0


def build_handler(client: HttpClient, settings: DispatcherSettings):
    def handle(message: ReceivedMessage) -> None:
        task = AgentTask.model_validate_json(message.body)
        headers: dict[str, str] = {"content-type": "application/json"}
        propagate.inject(headers)
        response = client.post(
            f"{settings.agent_url.rstrip('/')}/invocations",
            content=message.body,
            headers=headers,
            timeout=settings.agent_timeout_s,
        )
        response.raise_for_status()
        log.info(
            "agent_invoked",
            task_id=str(task.task_id),
            type=task.type,
            incident_id=str(task.incident_id),
            status=response.json().get("status"),
        )

    return handle


def main() -> None:
    settings = DispatcherSettings()
    configure_logging(settings)
    configure_telemetry(settings)
    queue = SqsQueueClient(settings.queue_endpoint, settings.queue_region)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with httpx.Client() as client:
        log.info("dispatcher_started", queue=settings.agent_tasks_queue, agent=settings.agent_url)
        consume(queue, settings.agent_tasks_queue, build_handler(client, settings), stop)
    log.info("dispatcher_stopped")


if __name__ == "__main__":
    main()
