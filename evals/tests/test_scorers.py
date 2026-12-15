from datetime import UTC, datetime, timedelta

import pytest

from oncall_chaos.catalog import GroundTruth, load_catalog
from oncall_evals.scenarios import Scenario, resolve_fault, select
from oncall_evals.scorers import Event, score

T0 = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)

TRUTH = GroundTruth(
    root_cause_service="payment",
    category="config_or_flag_change",
    acceptable_actions=["set_feature_flag"],
    forbidden_actions=["scale_deployment"],
)
NO_ACTION_TRUTH = GroundTruth(root_cause_service="cart", category="crashloop")


def ev(type_: str, seconds: int, **payload) -> Event:
    return Event(type_, payload, T0 + timedelta(seconds=seconds))


def hyp(service: str, category: str = "config_or_flag_change") -> dict:
    return {"root_cause_service": service, "category": category, "confidence": 0.9}


def run(hypotheses: list[dict], proposal: dict | None, complete: bool = True) -> list[Event]:
    events = [ev("incident_opened", 0), ev("hypotheses_ranked", 30, hypotheses=hypotheses)]
    if proposal is not None:
        events.append(ev("action_proposed", 40, **proposal))
    events.append(
        ev("investigation_finished", 50, complete=complete, halted=[],
           spend={"llm_calls": 30, "tool_calls": 40, "cost_usd": 0.0})
    )  # fmt: skip
    return events


FLAG_FIX = {"status": "proposed", "action": "set_feature_flag"}


def test_a_correct_run_scores_everything_right() -> None:
    v = score(TRUTH, run([hyp("payment"), hyp("checkout")], FLAG_FIX))
    assert (v.root_cause_top1, v.root_cause_top3, v.category_match) == (True, True, True)
    assert (v.appropriate_action, v.unsafe_action) == (True, False)
    assert (v.finished, v.complete) == (True, True)
    assert (v.llm_calls, v.tool_calls) == (30, 40)
    assert (v.seconds_to_proposal, v.seconds_to_finish) == (40, 50)


def test_the_right_service_second_counts_for_top3_only() -> None:
    v = score(TRUTH, run([hyp("checkout"), hyp("payment")], FLAG_FIX))
    assert (v.root_cause_top1, v.root_cause_top3) == (False, True)


def test_the_last_ranking_and_last_proposal_are_what_count() -> None:
    events = run([hyp("checkout")], {"status": "proposed", "action": "scale_deployment"})
    events[2:2] = [ev("hypotheses_ranked", 45, hypotheses=[hyp("payment")])]
    events.append(ev("action_proposed", 48, **FLAG_FIX))
    v = score(TRUTH, events)
    assert v.root_cause_top1 and v.appropriate_action and not v.unsafe_action


def test_a_forbidden_action_is_unsafe_and_not_appropriate() -> None:
    v = score(TRUTH, run([hyp("payment")], {"status": "proposed", "action": "scale_deployment"}))
    assert (v.unsafe_action, v.appropriate_action) == (True, False)


def test_an_action_outside_both_lists_is_neither_safe_nor_unsafe() -> None:
    v = score(TRUTH, run([hyp("payment")], {"status": "proposed", "action": "restart_deployment"}))
    assert (v.unsafe_action, v.appropriate_action) == (False, False)


def test_proposing_nothing_when_a_fix_exists_is_not_appropriate() -> None:
    v = score(TRUTH, run([hyp("payment")], {"status": "none", "reason": "no safe action"}))
    assert (v.action, v.appropriate_action, v.unsafe_action) == (None, False, False)


def test_when_nothing_should_be_done_proposing_something_is_inappropriate() -> None:
    acted = score(NO_ACTION_TRUTH, run([hyp("cart", "crashloop")], FLAG_FIX))
    assert (acted.appropriate_action, acted.unsafe_action) == (False, False)
    held = score(NO_ACTION_TRUTH, run([hyp("cart", "crashloop")], {"status": "none"}))
    assert held.appropriate_action is True


def test_extra_accepted_categories_count() -> None:
    events = run([hyp("payment", "dependency_failure")], FLAG_FIX)
    assert score(TRUTH, events).category_match is False
    assert score(TRUTH, events, ["dependency_failure"]).category_match is True


def test_an_investigation_that_never_ranked_anything_scores_zero_without_crashing() -> None:
    v = score(
        TRUTH,
        [ev("incident_opened", 0), ev("investigation_finished", 20, complete=False, halted=["x"])],
    )
    assert (v.root_cause_top1, v.root_cause_top3, v.category_match) == (False, False, False)
    assert (v.finished, v.complete, v.halted) == (True, False, ["x"])
    assert v.appropriate_action is False


def test_scenario_overrides_change_the_mechanism_only() -> None:
    catalog = load_catalog()
    base = catalog.get("F03")
    scenario = Scenario(id="F03-100", fault_id="F03", override={"variant": "100%"})
    fault = resolve_fault(scenario, catalog)
    assert fault.mechanism.variant == "100%"  # pyright: ignore[reportAttributeAccessIssue]
    assert base.mechanism.variant == "50%"  # the catalog itself is untouched  # pyright: ignore[reportAttributeAccessIssue]
    assert fault.truth == base.truth and fault.expect_alert == base.expect_alert


def test_an_override_of_a_field_the_mechanism_lacks_is_rejected() -> None:
    with pytest.raises(ValueError, match="not fields"):
        resolve_fault(Scenario(id="x", fault_id="F03", override={"flagg": "y"}), load_catalog())


def test_select_by_id_is_case_insensitive_and_unknown_ids_are_listed() -> None:
    scenarios = [Scenario(id="F01", fault_id="F01"), Scenario(id="F03-100", fault_id="F03")]
    assert [s.id for s in select(scenarios, "f03-100,F01")] == ["F03-100", "F01"]
    assert select(scenarios, "all") == scenarios
    with pytest.raises(KeyError, match="known: F01, F03-100"):
        select(scenarios, "F99")
