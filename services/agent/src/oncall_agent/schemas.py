"""What the agent produces. Each schema doubles as the input schema of a local 'submit'
tool, which is how a model step hands back structured results."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Domain = Literal["metrics", "logs", "traces", "kubernetes", "changes"]
DOMAINS: tuple[Domain, ...] = ("metrics", "logs", "traces", "kubernetes", "changes")
Category = Literal[
    "bad_deploy",
    "config_or_flag_change",
    "dependency_failure",
    "resource_exhaustion",
    "crashloop",
    "network_degradation",
    "traffic_spike",
    "queue_backlog",
    "unknown",
]
ActionType = Literal[
    "rollback_deployment", "restart_deployment", "scale_deployment", "set_feature_flag", "none"
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TriagePlan(Strict):
    summary: str = Field(description="One or two sentences: what is failing and since when")
    focus_services: list[str] = Field(
        description="Services to investigate first, most suspicious first"
    )
    investigators: list[Domain] = Field(
        description="Which investigators to run; include 'changes' unless clearly irrelevant"
    )
    initial_hypotheses: list[str] = Field(description="Up to three candidate explanations to test")


class EvidenceItem(Strict):
    claim: str = Field(description="What this evidence shows, in one sentence")
    source: str = Field(description="Label of the tool result that supports the claim, e.g. R2")
    excerpt: str = Field(description="A short passage copied exactly from that tool result")
    service: str = Field(description="The service the claim is about")
    observed_at: str | None = Field(
        default=None, description="ISO timestamp the claim refers to, if any"
    )


class Findings(Strict):
    evidence: list[EvidenceItem]
    notes: str = Field(
        default="", description="Anything relevant that the evidence does not capture"
    )


class Hypothesis(Strict):
    statement: str
    root_cause_service: str
    category: Category
    confidence: float = Field(ge=0, le=1)
    supporting: list[str] = Field(description="Evidence ids (E1, E2, ...) that support it")
    contradicting: list[str] = Field(
        default_factory=list, description="Evidence ids that argue against it"
    )


class Synthesis(Strict):
    timeline: list[str] = Field(description="Key events in order, each with its time")
    hypotheses: list[Hypothesis] = Field(description="Ranked, most likely first")


class Gap(Strict):
    domain: Domain
    question: str


class CriticVerdict(Strict):
    accept: bool = Field(
        description="True if the top hypothesis is well supported and alternatives were checked"
    )
    problems: list[str] = Field(default_factory=list)
    gaps: list[Gap] = Field(
        default_factory=list, description="Targeted questions for another investigation round"
    )


class FinalVerdict(Strict):
    """The last review: no further investigation can run, so there are no gaps to ask about."""

    accept: bool = Field(
        description="True if the top hypothesis is well supported by its cited evidence"
    )
    problems: list[str] = Field(
        default_factory=list,
        description="If not accepted: what the evidence does not support, for the operator",
    )


class ActionChoice(Strict):
    action: ActionType
    arguments: dict[str, str | int] = Field(
        description="Arguments for the action tool; empty for 'none'"
    )
    rationale: str
    expected_effect: str


class Postmortem(Strict):
    summary: str = Field(description="One paragraph: what happened, from alert to resolution")
    root_cause: str = Field(description="The underlying cause, not the symptom")
    what_fixed_it: str = Field(description="The action taken and why it resolved the incident")
    evidence: list[str] = Field(description="Evidence ids (E1, E2, ...) the summary relies on")
    prevent: str = Field(description="One concrete suggestion to prevent a recurrence")
