"""Fan-out of Postgres NOTIFY messages to server-sent-event subscribers.

One LISTEN connection per process; each SSE client gets a bounded queue. Notifications
only say *what* changed; clients re-read rows, so a dropped notification costs at most
a slightly late update (the next heartbeat or change re-syncs), never wrong data.
"""

import asyncio
import contextlib
import json
from typing import Any

import psycopg
import structlog
from sqlalchemy.engine import make_url

log = structlog.get_logger(__name__)
CHANNEL = "oncall_events"


def build_dsn(sqlalchemy_url: str) -> str:
    return (
        make_url(sqlalchemy_url).set(drivername="postgresql").render_as_string(hide_password=False)
    )


class Broadcaster:
    def __init__(self, dsn: str, queue_size: int = 256) -> None:
        self._dsn = dsn
        self._queue_size = queue_size
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.connected = asyncio.Event()

    @contextlib.contextmanager
    def subscribe(self):
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def publish(self, message: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(message)

    async def run(self) -> None:
        backoff = 1.0
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(
                    self._dsn, autocommit=True
                ) as conn:
                    await conn.execute(f"LISTEN {CHANNEL}")
                    self.connected.set()
                    backoff = 1.0
                    log.info("listening", channel=CHANNEL)
                    async for notify in conn.notifies():
                        with contextlib.suppress(ValueError):
                            self.publish(json.loads(notify.payload))
            except asyncio.CancelledError:
                raise
            except Exception:
                self.connected.clear()
                log.exception("listen_failed", retry_in_s=backoff)
                # Tell subscribers to re-sync after the gap.
                self.publish({"kind": "resync"})
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)


def format_sse(event: str, data: Any, event_id: int | None = None) -> str:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data, default=str)}")
    return "\n".join(lines) + "\n\n"


async def next_message(
    queue: asyncio.Queue[dict[str, Any]], heartbeat_s: float
) -> dict[str, Any] | None:
    """Next notification, or None when the heartbeat interval passes without one."""
    try:
        return await asyncio.wait_for(queue.get(), timeout=heartbeat_s)
    except TimeoutError:
        return None
