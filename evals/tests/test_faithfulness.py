from datetime import UTC, datetime

from oncall_evals.faithfulness import cases, hypothesis_case, postmortem_case
from oncall_evals.scorers import Event

T0 = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)

EVIDENCE = [
    {"id": "E1", "domain": "changes", "service": "flagd", "claim": "paymentFailure turned on",
     "excerpt": "feature flag paymentFailure changed: off -> 50%"},
    {"id": "E2", "domain": "logs", "service": "payment", "claim": "Invalid token errors",
     "excerpt": "Payment request failed. Invalid token."},
    {"id": "E3", "domain": "metrics", "service": "cart", "claim": "cart is healthy",
     "excerpt": "error_ratio 0.0"},
]  # fmt: skip
HYPOTHESES = [
    {"statement": "The paymentFailure flag was set to 50%", "root_cause_service": "payment",
     "category": "config_or_flag_change", "confidence": 0.9, "supporting": ["E1", "E2", "E99"]},
]  # fmt: skip


def ev(type_: str, **payload) -> Event:
    return Event(type_, payload, T0)


def ranked() -> Event:
    return ev("hypotheses_ranked", hypotheses=HYPOTHESES, evidence=EVIDENCE)


def test_the_hypothesis_is_judged_against_only_the_evidence_it_cites() -> None:
    case = hypothesis_case([ev("incident_opened"), ranked()])
    assert case is not None and case.name == "hypothesis"
    assert case.output.startswith("The root cause is in payment (config or flag change):")
    assert len(case.context) == 2  # E1 and E2; E99 is unknown, E3 is not cited
    assert 'Source text: "feature flag paymentFailure changed: off -> 50%"' in case.context[0]
    assert "(flagd)" in case.context[0]


def test_there_is_no_hypothesis_case_without_ranking_or_without_known_citations() -> None:
    assert hypothesis_case([ev("incident_opened")]) is None
    no_evidence = ev("hypotheses_ranked", hypotheses=HYPOTHESES, evidence=[])
    assert hypothesis_case([no_evidence]) is None
    # Runs recorded before evidence was part of the event cannot be judged either.
    assert hypothesis_case([ev("hypotheses_ranked", hypotheses=HYPOTHESES)]) is None


def test_the_last_ranking_is_the_one_judged() -> None:
    first = ev(
        "hypotheses_ranked", hypotheses=[{**HYPOTHESES[0], "statement": "old"}], evidence=EVIDENCE
    )
    case = hypothesis_case([first, ranked()])
    assert case is not None and "old" not in case.output


def test_the_postmortem_is_judged_against_all_evidence_the_fix_and_the_recovery_check() -> None:
    events = [
        ranked(),
        ev(
            "action_executed",
            action="set_feature_flag",
            arguments={"flag": "paymentFailure"},
            approved_by="ops",
        ),
        ev("verify_completed", recovered=True, alerts_firing=0, error_ratios={"payment": 0.0}),
        ev(
            "postmortem_written",
            summary="Payment failed.",
            root_cause="The flag.",
            what_fixed_it="Set it off.",
        ),
    ]
    case = postmortem_case(events)
    assert case is not None and case.name == "postmortem"
    assert case.output == "Payment failed. The flag. Set it off."
    assert len(case.context) == 3 + 2  # all three evidence items, the action, the recovery check
    assert any("recovered=True" in c for c in case.context)


def test_no_postmortem_case_when_none_was_written() -> None:
    assert postmortem_case([ranked()]) is None
    assert [c.name for c in cases([ranked()])] == ["hypothesis"]
