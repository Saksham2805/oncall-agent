"""Agent HTTP server on the AgentCore Runtime contract: POST /invocations, GET /ping, port 8080."""

from datetime import UTC, datetime

import structlog
from fastapi import FastAPI

from oncall_agent.stub import run_stub
from oncall_common import DataPlaneSettings, configure_logging, configure_telemetry
from oncall_common.db.session import build_engine, build_session_factory, transaction
from oncall_common.schemas import AgentTask

log = structlog.get_logger(__name__)


class AgentSettings(DataPlaneSettings):
    service_name: str = "agent"


def create_app(settings: AgentSettings | None = None) -> FastAPI:
    settings = settings or AgentSettings()
    configure_logging(settings)
    configure_telemetry(settings)
    factory = build_session_factory(build_engine(settings.database_url))
    app = FastAPI(title="oncall-agent", version=settings.service_version)
    started = datetime.now(UTC)

    @app.post("/invocations")
    def invoke(task: AgentTask) -> dict[str, str]:
        with transaction(factory) as session:
            result = run_stub(session, task)
        log.info("invocation_handled", incident_id=str(task.incident_id), type=task.type, **result)
        return result

    @app.get("/ping")
    def ping() -> dict[str, object]:
        return {"status": "Healthy", "time_of_last_update": int(started.timestamp())}

    return app
