"""SQS-compatible queue client (ElasticMQ locally, Amazon SQS on AWS).

Trace context travels in a ``traceparent`` message attribute so a single trace covers
ingest -> correlator -> dispatcher -> agent.
"""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

import boto3
import structlog
from botocore.config import Config
from opentelemetry import context, propagate, trace

if TYPE_CHECKING:
    from mypy_boto3_sqs import SQSClient

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ReceivedMessage:
    body: str
    receipt_handle: str
    message_id: str
    receive_count: int
    attributes: dict[str, str] = field(default_factory=dict)


class QueueClient(Protocol):
    def send(self, queue: str, body: str, group_id: str, dedup_id: str) -> None: ...

    def receive(
        self, queue: str, max_messages: int = 10, wait_s: int = 10
    ) -> list[ReceivedMessage]: ...

    def delete(self, queue: str, receipt_handle: str) -> None: ...


class SqsQueueClient:
    def __init__(self, endpoint: str | None, region: str) -> None:
        config = Config(retries={"max_attempts": 5, "mode": "standard"})
        self._client: SQSClient
        if endpoint:
            # ElasticMQ ignores credentials, but boto3 refuses to sign without some.
            self._client = boto3.client(
                "sqs",
                endpoint_url=endpoint,
                region_name=region,
                config=config,
                aws_access_key_id="local",
                aws_secret_access_key="local",  # noqa: S106
            )
        else:
            # Real SQS: the default AWS credential chain (IAM role, env, profile).
            self._client = boto3.client("sqs", region_name=region, config=config)
        self._urls: dict[str, str] = {}

    def _url(self, queue: str) -> str:
        if queue not in self._urls:
            self._urls[queue] = self._client.get_queue_url(QueueName=queue)["QueueUrl"]
        return self._urls[queue]

    def send(self, queue: str, body: str, group_id: str, dedup_id: str) -> None:
        carrier: dict[str, str] = {}
        propagate.inject(carrier)
        attributes = {k: {"DataType": "String", "StringValue": v} for k, v in carrier.items()}
        self._client.send_message(
            QueueUrl=self._url(queue),
            MessageBody=body,
            MessageGroupId=group_id,
            MessageDeduplicationId=dedup_id[:128],
            MessageAttributes=attributes,  # pyright: ignore[reportArgumentType]
        )

    def receive(
        self, queue: str, max_messages: int = 10, wait_s: int = 10
    ) -> list[ReceivedMessage]:
        response = self._client.receive_message(
            QueueUrl=self._url(queue),
            MaxNumberOfMessages=max_messages,
            WaitTimeSeconds=wait_s,
            MessageAttributeNames=["All"],
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        return [
            ReceivedMessage(
                body=m.get("Body", ""),
                receipt_handle=m.get("ReceiptHandle", ""),
                message_id=m.get("MessageId", ""),
                receive_count=int(m.get("Attributes", {}).get("ApproximateReceiveCount", "1")),
                attributes={
                    k: v["StringValue"]
                    for k, v in m.get("MessageAttributes", {}).items()
                    if "StringValue" in v
                },
            )
            for m in response.get("Messages", [])
        ]

    def delete(self, queue: str, receipt_handle: str) -> None:
        self._client.delete_message(QueueUrl=self._url(queue), ReceiptHandle=receipt_handle)

    def ping(self, queue: str) -> None:
        self._client.get_queue_attributes(QueueUrl=self._url(queue), AttributeNames=["QueueArn"])


Handler = Callable[[ReceivedMessage], None]


def consume(
    client: QueueClient,
    queue: str,
    handler: Handler,
    stop: threading.Event,
    wait_s: int = 10,
    idle_sleep_s: float = 1.0,
) -> None:
    """Receive-handle-delete loop.

    A message is deleted only after its handler returns. If the handler raises, the
    message becomes visible again after the queue's visibility timeout and is retried;
    after the queue's maxReceiveCount it moves to the dead-letter queue. Handlers must
    therefore be idempotent.
    """
    tracer = trace.get_tracer(__name__)
    while not stop.is_set():
        try:
            messages = client.receive(queue, wait_s=wait_s)
        except Exception:
            log.exception("queue_receive_failed", queue=queue)
            stop.wait(idle_sleep_s * 5)
            continue
        for message in messages:
            token = context.attach(propagate.extract(message.attributes))
            try:
                with tracer.start_as_current_span(f"consume {queue}"):
                    handler(message)
                client.delete(queue, message.receipt_handle)
            except Exception:
                log.exception(
                    "message_handler_failed",
                    queue=queue,
                    message_id=message.message_id,
                    receive_count=message.receive_count,
                )
            finally:
                context.detach(token)
        if not messages:
            time.sleep(0)  # long polling already waited; yield to other threads
