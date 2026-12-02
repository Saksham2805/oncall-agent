"""Ingest service entry point.

Phase 0 skeleton: health endpoint only. Webhook handling arrives in Phase 2.
"""

from fastapi import FastAPI

from oncall_common import CommonSettings, configure_logging, configure_telemetry


def create_app(settings: CommonSettings | None = None) -> FastAPI:
    settings = settings or CommonSettings(service_name="ingest")
    configure_logging(settings)
    configure_telemetry(settings)

    app = FastAPI(title="oncall-ingest", version=settings.service_version)

    @app.get("/healthz")
    def check_health() -> dict[str, str]:
        return {"status": "ok", "service": settings.service_name}

    return app
