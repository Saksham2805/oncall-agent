"""Messages exchanged between services over the queues. Versioned by the ``schema`` field."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AlertMessage(Message):
    """An alert whose state changed, published by ingest for the correlator."""

    schema_: Literal["alert.v1"] = Field(default="alert.v1", alias="schema")
    alert_id: uuid.UUID
    fingerprint: str
    alertname: str
    service: str
    severity: str
    status: Literal["firing", "resolved"]
    starts_at: datetime
    ends_at: datetime | None = None
    received_at: datetime

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    def dedup_id(self) -> str:
        return f"{self.fingerprint}:{self.starts_at.isoformat()}:{self.status}"


class AgentTask(Message):
    """Work for the agent: start an investigation, resume after a decision, or answer."""

    schema_: Literal["agent_task.v1"] = Field(default="agent_task.v1", alias="schema")
    task_id: uuid.UUID = Field(default_factory=uuid.uuid4)
    type: Literal["start", "resume", "followup"]
    incident_id: uuid.UUID
    thread_id: uuid.UUID
    resume_payload: dict[str, Any] | None = None
    question: str | None = None

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    def dedup_id(self) -> str:
        # A start is deduplicated per incident; resumes and follow-ups per task.
        return f"{self.incident_id}:start" if self.type == "start" else str(self.task_id)


def dump(message: Message) -> str:
    return message.model_dump_json(by_alias=True)
