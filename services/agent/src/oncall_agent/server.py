"""Agent HTTP server on the AgentCore Runtime contract: POST /invocations, GET /ping, port 8080.

Mode "langgraph" runs the investigation graph on the configured model provider
(OpenRouter). Mode "stub" records a placeholder investigation and needs no model or tools
(tests, or a cluster without model access).
"""

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Literal

import anyio
import structlog
from fastapi import FastAPI
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from oncall_agent.graph import build_graph
from oncall_agent.llm import build_llm
from oncall_agent.runner import run_investigation
from oncall_agent.settings import AgentSettings as BaseAgentSettings
from oncall_agent.stub import run_stub
from oncall_agent.toolbox import GatewayToolbox
from oncall_common import configure_logging, configure_telemetry
from oncall_common.db.session import build_dsn, build_engine, build_session_factory, transaction
from oncall_common.schemas import AgentTask

log = structlog.get_logger(__name__)


class AgentSettings(BaseAgentSettings):
    mode: Literal["langgraph", "stub"] = "langgraph"


def create_app(settings: AgentSettings | None = None) -> FastAPI:
    settings = settings or AgentSettings()
    configure_logging(settings)
    configure_telemetry(settings)
    factory = build_session_factory(build_engine(settings.database_url))
    started = datetime.now(UTC)
    resources: dict[str, object] = {}

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.mode == "stub":
            yield
            return
        pool = AsyncConnectionPool(
            build_dsn(settings.database_url),
            open=False,
            max_size=5,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        )
        await pool.open()
        saver = AsyncPostgresSaver(pool)  # pyright: ignore[reportArgumentType]
        await saver.setup()  # idempotent: creates checkpoint tables on first start
        resources["graph"] = build_graph().compile(checkpointer=saver)
        resources["llm"] = build_llm(settings)
        yield
        await pool.close()

    app = FastAPI(title="oncall-agent", version=settings.service_version, lifespan=lifespan)

    @app.post("/invocations")
    async def invoke(task: AgentTask) -> dict[str, str]:
        if settings.mode == "stub":

            def run() -> dict[str, str]:
                with transaction(factory) as session:
                    return run_stub(session, task)

            result = await anyio.to_thread.run_sync(run)
        else:
            result = await run_investigation(
                task=task,
                settings=settings,
                factory=factory,
                graph=resources["graph"],
                llm=resources["llm"],  # pyright: ignore[reportArgumentType]
                toolbox_factory=lambda incident, inv: GatewayToolbox(
                    settings.gateway_url, settings.token(), incident, inv
                ),
            )
        log.info("invocation_handled", incident_id=str(task.incident_id), type=task.type, **result)
        return result

    @app.get("/ping")
    def ping() -> dict[str, object]:
        return {"status": "Healthy", "time_of_last_update": int(started.timestamp())}

    return app
