"""Recording an operator's decision on a proposed action.

Turns an approve/reject/ask into the `AgentTask` that wakes the paused investigation:
approve and reject resume the same decision point; ask runs as a follow-up question. No
login system here — `actor` is a free-text name the operator types in, consistent with
the rest of this single-operator project.
"""

import uuid
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from oncall_common.approvals import mint_approval
from oncall_common.db.incidents import append_event
from oncall_common.db.models import Incident, IncidentEvent
from oncall_common.schemas import AgentTask


class DecisionRequest(BaseModel):
    action: Literal["approve", "reject", "ask"]
    actor: str
    reason: str | None = None
    question: str | None = None


class DecisionError(Exception):
    """Base for errors the route turns into an HTTP response."""


class IncidentNotFoundError(DecisionError):
    pass


class DecisionConflictError(DecisionError):
    """The incident isn't awaiting a decision, or there's nothing to decide on."""


def record_decision(
    session: Session,
    incident_id: uuid.UUID,
    decision: DecisionRequest,
    approval_secret: str | None,
) -> AgentTask:
    incident = session.get(Incident, incident_id)
    if incident is None:
        raise IncidentNotFoundError("incident not found")
    if incident.status != "awaiting_approval":
        raise DecisionConflictError(f"incident is {incident.status}, not awaiting a decision")
    proposed = session.scalars(
        select(IncidentEvent)
        .where(IncidentEvent.incident_id == incident_id, IncidentEvent.type == "action_proposed")
        .order_by(IncidentEvent.id.desc())
        .limit(1)
    ).first()
    if proposed is None:
        raise DecisionConflictError("no proposal to decide on")
    proposal = proposed.payload

    append_event(
        session,
        incident_id,
        "decision_recorded",
        {
            "action": decision.action,
            "actor": decision.actor,
            "reason": decision.reason,
            "question": decision.question,
        },
    )

    if decision.action == "approve":
        if not approval_secret:
            raise DecisionConflictError("no approval key configured")
        token = mint_approval(
            approval_secret,
            proposal["action"],
            proposal["arguments"],
            approved_by=decision.actor,
            incident_id=str(incident_id),
            proposal_id=str(proposed.id),
        )
        resume_payload = {
            "action": "approve",
            "approval_token": token,
            "approved_by": decision.actor,
        }
        return AgentTask(
            type="resume", incident_id=incident_id, thread_id=incident.thread_id,
            resume_payload=resume_payload,
        )  # fmt: skip
    if decision.action == "reject":
        resume_payload = {"action": "reject", "reason": decision.reason}
        return AgentTask(
            type="resume", incident_id=incident_id, thread_id=incident.thread_id,
            resume_payload=resume_payload,
        )  # fmt: skip
    return AgentTask(
        type="followup", incident_id=incident_id, thread_id=incident.thread_id,
        question=decision.question,
    )  # fmt: skip
