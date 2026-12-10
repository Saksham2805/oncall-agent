"""Ingest service: receives Alertmanager webhooks, stores alerts, publishes state changes."""

import hmac
from typing import Annotated

import structlog
from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import Field

from oncall_common import DataPlaneSettings, configure_logging, configure_telemetry
from oncall_common.db.session import build_engine, build_session_factory, ping
from oncall_common.queue import QueueClient, SqsQueueClient
from oncall_ingest.alertmanager import WebhookPayload, normalize
from oncall_ingest.store import ingest_alerts

log = structlog.get_logger(__name__)


class IngestSettings(DataPlaneSettings):
    service_name: str = "ingest"
    webhook_token: str | None = Field(
        default=None, description="Bearer token Alertmanager must present; None disables the check"
    )


def create_app(settings: IngestSettings | None = None, queue: QueueClient | None = None) -> FastAPI:
    settings = settings or IngestSettings()
    configure_logging(settings)
    configure_telemetry(settings)
    engine = build_engine(settings.database_url)
    factory = build_session_factory(engine)
    queue_client: QueueClient = queue or SqsQueueClient(
        settings.queue_endpoint, settings.queue_region
    )

    app = FastAPI(title="oncall-ingest", version=settings.service_version)

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        if settings.webhook_token is None:
            return
        expected = f"Bearer {settings.webhook_token}"
        if authorization is None or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing bearer token")

    @app.post(
        "/alertmanager", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_token)]
    )
    def receive_webhook(payload: WebhookPayload) -> dict[str, int]:
        # Sync handler: FastAPI runs it in a worker thread, so blocking DB and queue calls
        # never stall the event loop.
        alerts = [normalize(a) for a in payload.alerts]
        try:
            published = ingest_alerts(factory, queue_client, settings.alerts_queue, alerts)
        except Exception as exc:
            log.exception("ingest_failed", alerts=len(alerts))
            # 5xx makes Alertmanager retry; the retry republishes anything unpublished.
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "ingest failed") from exc
        log.info("webhook_ingested", received=len(alerts), published=published)
        return {"received": len(alerts), "published": published}

    @app.get("/healthz")
    def check_health() -> dict[str, str]:
        return {"status": "ok", "service": settings.service_name}

    @app.get("/readyz")
    def check_ready() -> dict[str, str]:
        try:
            ping(engine)
            if isinstance(queue_client, SqsQueueClient):
                queue_client.ping(settings.alerts_queue)
        except Exception as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        return {"status": "ready"}

    return app
