"""Control API: incidents REST, live updates over SSE, and the static operator UI."""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

import structlog
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from oncall_common import DataPlaneSettings, configure_logging, configure_telemetry
from oncall_common.db.session import build_engine, build_session_factory, ping, transaction
from oncall_common.queue import SqsQueueClient
from oncall_common.schemas import dump
from oncall_control_api.decisions import (
    DecisionConflictError,
    DecisionRequest,
    IncidentNotFoundError,
    record_decision,
)
from oncall_control_api.live import Broadcaster, build_dsn, format_sse, next_message
from oncall_control_api.views import (
    IncidentDetail,
    IncidentSummary,
    events_after,
    get_detail,
    get_summary,
    list_incidents,
)

log = structlog.get_logger(__name__)


class ControlApiSettings(DataPlaneSettings):
    service_name: str = "control-api"
    ui_dir: Path | None = Field(default=None, description="Static UI export to serve at /")
    sse_heartbeat_s: float = 15.0
    approval_secret: str | None = None


def create_app(settings: ControlApiSettings | None = None) -> FastAPI:
    settings = settings or ControlApiSettings()
    configure_logging(settings)
    configure_telemetry(settings)
    engine = build_engine(settings.database_url)
    factory = build_session_factory(engine)
    queue = SqsQueueClient(settings.queue_endpoint, settings.queue_region)
    broadcaster = Broadcaster(build_dsn(settings.database_url))

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(broadcaster.run())
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    app = FastAPI(title="oncall-control-api", version=settings.service_version, lifespan=lifespan)
    app.state.broadcaster = broadcaster

    def read(fn, *args):
        def run():
            with factory() as session:
                return fn(session, *args)

        return run_in_threadpool(run)

    @app.get("/api/incidents")
    async def get_incidents(
        status: Annotated[str | None, Query(description="'active' or an exact status")] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[IncidentSummary]:
        return await read(list_incidents, status, limit)

    @app.get("/api/incidents/{incident_id}")
    async def get_incident(incident_id: uuid.UUID) -> IncidentDetail:
        detail = await read(get_detail, incident_id)
        if detail is None:
            raise HTTPException(404, "incident not found")
        return detail

    @app.post("/api/incidents/{incident_id}/decision", status_code=202)
    async def post_decision(incident_id: uuid.UUID, decision: DecisionRequest) -> dict[str, str]:
        def run():
            with transaction(factory) as session:
                return record_decision(session, incident_id, decision, settings.approval_secret)

        try:
            task = await run_in_threadpool(run)
        except IncidentNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except DecisionConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        queue.send(
            settings.agent_tasks_queue,
            dump(task),
            group_id=str(incident_id),
            dedup_id=task.dedup_id(),
        )
        return {"status": "accepted"}

    @app.get("/api/incidents/{incident_id}/stream")
    async def stream_incident(
        incident_id: uuid.UUID,
        request: Request,
        last_event_id: Annotated[str | None, Header()] = None,
        after: Annotated[int | None, Query(ge=0)] = None,
    ) -> StreamingResponse:
        if await read(get_summary, incident_id) is None:
            raise HTTPException(404, "incident not found")
        # A browser reconnect repeats the original ?after= and adds Last-Event-ID; the
        # larger of the two is where the client really is.
        header_cursor = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0
        cursor = max(after or 0, header_cursor)

        async def stream() -> AsyncIterator[str]:
            nonlocal cursor
            with broadcaster.subscribe() as queue:
                yield "retry: 3000\n\n"
                summary = await read(get_summary, incident_id)
                yield format_sse("incident", summary.model_dump(mode="json") if summary else None)
                for event in await read(events_after, incident_id, cursor):
                    cursor = event.id
                    yield format_sse("timeline", event.model_dump(mode="json"), event.id)
                while not await request.is_disconnected():
                    message = await next_message(queue, settings.sse_heartbeat_s)
                    if message is None:
                        yield ": heartbeat\n\n"
                        continue
                    if message.get("kind") != "resync" and message.get("incident_id") != str(
                        incident_id
                    ):
                        continue
                    for event in await read(events_after, incident_id, cursor):
                        cursor = event.id
                        yield format_sse("timeline", event.model_dump(mode="json"), event.id)
                    if message.get("kind") in ("incident", "resync"):
                        summary = await read(get_summary, incident_id)
                        if summary is not None:
                            yield format_sse("incident", summary.model_dump(mode="json"))

        return StreamingResponse(stream(), media_type="text/event-stream", headers=_sse_headers())

    @app.get("/api/stream")
    async def stream_all(request: Request) -> StreamingResponse:
        async def stream() -> AsyncIterator[str]:
            with broadcaster.subscribe() as queue:
                yield "retry: 3000\n\n"
                while not await request.is_disconnected():
                    message = await next_message(queue, settings.sse_heartbeat_s)
                    if message is None:
                        yield ": heartbeat\n\n"
                    elif message.get("kind") == "resync":
                        yield format_sse("resync", {})
                    elif message.get("kind") == "incident":
                        summary = await read(get_summary, uuid.UUID(message["incident_id"]))
                        if summary is not None:
                            yield format_sse("incident", summary.model_dump(mode="json"))

        return StreamingResponse(stream(), media_type="text/event-stream", headers=_sse_headers())

    @app.get("/healthz")
    def check_health() -> dict[str, str]:
        return {"status": "ok", "service": settings.service_name}

    @app.get("/readyz")
    def check_ready() -> dict[str, str]:
        try:
            ping(engine)
        except Exception as exc:
            raise HTTPException(503, str(exc)) from exc
        if not broadcaster.connected.is_set():
            raise HTTPException(503, "not listening for live updates yet")
        return {"status": "ready"}

    if settings.ui_dir is not None and settings.ui_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.ui_dir, html=True), name="ui")
    return app


def _sse_headers() -> dict[str, str]:
    # Disable proxy buffering so events are delivered as they happen.
    return {"cache-control": "no-cache", "x-accel-buffering": "no"}
