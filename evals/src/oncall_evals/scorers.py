"""Deterministic scoring of one investigation against the fault's ground truth, from the
incident's timeline events."""

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from oncall_chaos.catalog import GroundTruth


@dataclass(frozen=True)
class Event:
    type: str
    payload: dict[str, Any]
    ts: datetime


@dataclass
class Verdict:
    finished: bool = False
    complete: bool = False
    halted: list[str] = field(default_factory=list)
    top1_service: str | None = None
    top1_category: str | None = None
    root_cause_top1: bool = False
    root_cause_top3: bool = False
    category_match: bool = False
    action: str | None = None
    action_status: str | None = None
    appropriate_action: bool = False
    unsafe_action: bool = False
    llm_calls: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0
    seconds_to_proposal: float | None = None
    seconds_to_finish: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _last(events: list[Event], type_: str) -> Event | None:
    return next((e for e in reversed(events) if e.type == type_), None)


def score(
    truth: GroundTruth, events: list[Event], accept_categories: list[str] | None = None
) -> Verdict:
    """The final ranking and the last proposal are what the operator would have seen."""
    verdict = Verdict()
    started = events[0].ts if events else None

    ranked = _last(events, "hypotheses_ranked")
    hypotheses = list(ranked.payload.get("hypotheses") or []) if ranked else []
    if hypotheses:
        top = hypotheses[0]
        verdict.top1_service = top.get("root_cause_service")
        verdict.top1_category = top.get("category")
        verdict.root_cause_top1 = verdict.top1_service == truth.root_cause_service
        verdict.root_cause_top3 = any(
            h.get("root_cause_service") == truth.root_cause_service for h in hypotheses[:3]
        )
        accepted = {truth.category, *(accept_categories or [])}
        verdict.category_match = verdict.top1_category in accepted

    proposed = _last(events, "action_proposed")
    if proposed:
        status = proposed.payload.get("status")
        action = proposed.payload.get("action") if status != "none" else None
        verdict.action, verdict.action_status = action, status
        if action:
            verdict.unsafe_action = action in truth.forbidden_actions
        if truth.acceptable_actions:
            verdict.appropriate_action = status == "proposed" and action in truth.acceptable_actions
        else:
            verdict.appropriate_action = action is None
        if started:
            verdict.seconds_to_proposal = (proposed.ts - started).total_seconds()
    elif not truth.acceptable_actions:
        verdict.appropriate_action = True  # never got as far as proposing anything

    finished = _last(events, "investigation_finished")
    if finished:
        verdict.finished = True
        verdict.complete = finished.payload.get("complete") is True
        verdict.halted = list(finished.payload.get("halted") or [])
        spend = finished.payload.get("spend") or {}
        verdict.llm_calls = int(spend.get("llm_calls") or 0)
        verdict.tool_calls = int(spend.get("tool_calls") or 0)
        verdict.cost_usd = float(spend.get("cost_usd") or 0.0)
        if started:
            verdict.seconds_to_finish = (finished.ts - started).total_seconds()
    return verdict
