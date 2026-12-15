"""Is what the agent concluded supported by the evidence it cites?

The agent already checks that every citation quotes a real tool result. This checks the next
step: whether the hypothesis, and later the postmortem, say more than those quotes support.
Two cases per investigation are built from its timeline events and judged with DeepEval's
FaithfulnessMetric.
"""

from dataclasses import dataclass
from typing import Any

from oncall_evals.scorers import Event


@dataclass(frozen=True)
class Case:
    name: str
    input: str
    output: str
    context: list[str]


def _last(events: list[Event], type_: str) -> Event | None:
    return next((e for e in reversed(events) if e.type == type_), None)


def _evidence_line(item: dict[str, Any]) -> str:
    where = f" ({item['service']})" if item.get("service") else ""
    return f'{item["id"]}{where}: {item["claim"]} Source text: "{item["excerpt"]}"'


def hypothesis_case(events: list[Event]) -> Case | None:
    """The top hypothesis against the evidence it cites in support."""
    ranked = _last(events, "hypotheses_ranked")
    if ranked is None or not ranked.payload.get("hypotheses"):
        return None
    top = ranked.payload["hypotheses"][0]
    by_id = {e["id"]: e for e in ranked.payload.get("evidence") or []}
    cited = [by_id[i] for i in top.get("supporting") or [] if i in by_id]
    if not cited:
        return None
    output = (
        f"The root cause is in {top['root_cause_service']} ({top['category'].replace('_', ' ')}): "
        f"{top['statement']}"
    )
    return Case(
        "hypothesis",
        "What is the root cause of the incident?",
        output,
        [_evidence_line(e) for e in cited],
    )


def postmortem_case(events: list[Event]) -> Case | None:
    """The postmortem against all the evidence plus what was done and how recovery was checked."""
    post = _last(events, "postmortem_written")
    ranked = _last(events, "hypotheses_ranked")
    if post is None or ranked is None:
        return None
    p = post.payload
    context = [_evidence_line(e) for e in ranked.payload.get("evidence") or []]
    if executed := _last(events, "action_executed"):
        context.append(
            f"Action taken: {executed.payload.get('action')} {executed.payload.get('arguments')}, "
            f"approved by {executed.payload.get('approved_by')}."
        )
    if verified := _last(events, "verify_completed"):
        v = verified.payload
        context.append(
            f"Recovery check: recovered={v.get('recovered')}, "
            f"alerts firing={v.get('alerts_firing')}, error ratios={v.get('error_ratios')}."
        )
    if not context:
        return None
    output = " ".join(str(p[k]) for k in ("summary", "root_cause", "what_fixed_it") if p.get(k))
    return Case("postmortem", "Write the postmortem for the incident.", output, context)


def cases(events: list[Event]) -> list[Case]:
    return [c for c in (hypothesis_case(events), postmortem_case(events)) if c is not None]


def judge(case: Case, model: Any, threshold: float = 0.5) -> dict[str, Any]:
    """Run DeepEval's FaithfulnessMetric on one case with the given judge model."""
    from deepeval.metrics import FaithfulnessMetric
    from deepeval.test_case import LLMTestCase

    metric = FaithfulnessMetric(
        threshold=threshold, model=model, include_reason=True, async_mode=False
    )
    test_case = LLMTestCase(
        input=case.input,
        actual_output=case.output,
        retrieval_context=case.context,  # pyright: ignore[reportArgumentType]
    )
    metric.measure(test_case)
    return {
        "case": case.name,
        "score": float(metric.score or 0.0),
        "passed": bool(metric.is_successful()),
        "reason": metric.reason,
    }
