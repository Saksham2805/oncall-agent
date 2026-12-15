"""Runs one invocation: start a new investigation, or resume one from its checkpoint.

The incident's thread_id is the LangGraph thread. If a previous attempt crashed (pod killed,
gateway outage), the dispatcher redelivers the task and the graph continues from the last
completed step; nothing already done is repeated or paid for twice.
"""

import asyncio
import uuid
from collections.abc import Callable
from typing import Any

import structlog
from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from oncall_agent.budget import Budget
from oncall_agent.graph import Deps
from oncall_agent.llm import LLM
from oncall_agent.recorder import Recorder
from oncall_agent.settings import AgentSettings
from oncall_common.db.models import CLOSED_STATUSES, Alert, Incident, Investigation
from oncall_common.db.session import transaction
from oncall_common.schemas import AgentTask

log = structlog.get_logger(__name__)
AGENT_VERSION = "langgraph-1"


def _open_investigation(
    factory: sessionmaker[Session], task: AgentTask, models: dict[str, str]
) -> tuple[Investigation, dict[str, Any]] | None:
    with transaction(factory) as session:
        incident = session.get(Incident, task.incident_id)
        if incident is None or incident.status in CLOSED_STATUSES:
            return None
        inv = session.scalars(
            select(Investigation).where(
                Investigation.incident_id == incident.id, Investigation.thread_id == task.thread_id
            )
        ).first()
        if inv is None:
            inv = Investigation(
                id=uuid.uuid4(),
                incident_id=incident.id,
                thread_id=task.thread_id,
                status="running",
                agent_version=AGENT_VERSION,
                model_config_=models,
            )
            session.add(inv)
        alerts = session.scalars(
            select(Alert).where(Alert.incident_id == incident.id).order_by(Alert.starts_at)
        ).all()
        snapshot = {
            "id": str(incident.id),
            "title": incident.title,
            "severity": incident.severity,
            "services": list(incident.services),
            "opened_at": incident.opened_at.isoformat(),
            "alerts": [
                {
                    "alertname": a.alertname,
                    "service": a.service,
                    "status": a.status,
                    "summary": a.summary,
                    "starts_at": a.starts_at.isoformat(),
                }
                for a in alerts
            ],
        }
        session.flush()
        session.expunge(inv)
        return inv, snapshot


async def run_investigation(
    *,
    task: AgentTask,
    settings: AgentSettings,
    factory: sessionmaker[Session],
    graph: Any,
    llm: LLM,
    toolbox_factory: Callable[[str, str], Any],
) -> dict[str, Any]:
    opened = await asyncio.to_thread(_open_investigation, factory, task, settings.models())
    if opened is None:
        return {"status": "skipped_closed"}
    inv, incident = opened
    if inv.status in ("completed", "partial"):
        return {"status": "already_done", "investigation_id": str(inv.id)}

    recorder = Recorder(factory, inv.incident_id, inv.id)
    budget = Budget(
        max_llm_calls=settings.max_llm_calls,
        max_tool_calls=settings.max_tool_calls,
        max_cost_usd=settings.max_cost_usd,
        llm_calls=inv.llm_calls,
        tool_calls=inv.tool_calls,
        tokens_in=inv.tokens_in,
        tokens_out=inv.tokens_out,
        cost_usd=float(inv.cost_usd),
    )
    config = {"configurable": {"thread_id": str(task.thread_id)}}
    snapshot = await graph.aget_state(config)
    resuming = bool(snapshot.next)
    if snapshot.values.get("report"):
        return {"status": "already_done", "investigation_id": str(inv.id)}

    # "start" continues the checkpoint after a crash (plain None) or begins a fresh run.
    # "resume"/"followup" carry an operator's decision; Command(resume=...) delivers it to
    # the paused `await_decision` node. If the thread isn't actually paused there (a stray
    # redelivery after it already moved on), LangGraph treats Command(resume=...) just like
    # None and continues from the checkpoint, so this is safe either way.
    if task.type == "start":
        await recorder.set_incident_status(
            "investigating", "investigation resumed" if resuming else "investigation started"
        )
        await recorder.event(
            "investigation_started",
            {"investigation_id": str(inv.id), "resumed": resuming, "models": settings.models()},
        )
        graph_input = None if resuming else {"incident": incident}
    elif task.type == "resume":
        graph_input = Command(resume=dict(task.resume_payload or {}))
    else:  # "followup"
        graph_input = Command(resume={"action": "ask", "question": task.question})

    async with toolbox_factory(str(inv.incident_id), str(inv.id)) as toolbox:
        deps = Deps(
            llm=llm,
            toolbox=toolbox,
            budget=budget,
            recorder=recorder,
            max_tool_calls_per_investigator=settings.max_tool_calls_per_investigator,
            max_critic_loops=settings.max_critic_loops,
            critic_enabled=settings.critic_enabled,
            verify_timeout_s=settings.verify_timeout_s,
            verify_poll_s=settings.verify_poll_s,
            verify_error_ratio_max=settings.verify_error_ratio_max,
            max_fix_attempts=settings.max_fix_attempts,
        )
        try:
            state = await asyncio.wait_for(
                graph.ainvoke(graph_input, config, context=deps),
                timeout=settings.wall_time_s,
            )
        except TimeoutError:
            await recorder.save_progress(budget.snapshot(), status="timed_out", finished=True)
            await recorder.event(
                "investigation_finished",
                {"complete": False, "halted": ["wall time exceeded"], "spend": budget.snapshot()},
            )
            await recorder.set_incident_status("monitoring", "investigation timed out")
            return {"status": "timed_out", "investigation_id": str(inv.id)}
        except Exception:
            # Transient failure: keep the checkpoint and the counters, let the dispatcher retry.
            await recorder.save_progress(budget.snapshot())
            raise

    if "__interrupt__" in state:
        # Paused for a human; could be hours. Keep the spend counters current in the
        # meantime, but leave Investigation.status as "running" -- it still is, just paused.
        await recorder.save_progress(budget.snapshot())
        return {"status": "awaiting_approval", "investigation_id": str(inv.id)}

    report = state.get("report") or {}
    status = "completed" if report.get("complete") else "partial"
    await recorder.save_progress(budget.snapshot(), status=status, finished=True)
    await recorder.set_incident_status("monitoring", f"investigation {status}")
    log.info(
        "investigation_finished",
        investigation_id=str(inv.id),
        status=status,
        root_cause=report.get("root_cause_service"),
        **budget.snapshot(),
    )
    return {
        "status": status,
        "investigation_id": str(inv.id),
        "root_cause_service": str(report.get("root_cause_service")),
    }
