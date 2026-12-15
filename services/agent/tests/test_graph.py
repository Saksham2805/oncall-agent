"""The investigation graph with a scripted model and fake tools: no model provider, no cluster.

The fake model answers by node and, for investigators, by domain, the way a real run
would: call tools, then submit findings that quote the results.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from oncall_agent.budget import Budget
from oncall_agent.graph import Deps, build_graph
from oncall_agent.llm import Reply
from oncall_agent.toolbox import ToolOutcome

FLAG_CHANGE = "feature flag paymentFailure changed: off -> 50%"
LOG_LINE = "Payment request failed. Invalid token."

TOOL_RESULTS = {
    "search_runbooks": {"runbooks": [{"title": "Payment service errors or timeouts"}]},
    "search_similar_incidents": {"incidents": []},
    "get_service_dependencies": {"callers": [{"service": "checkout"}], "callees": []},
    "list_recent_changes": {
        "changes": [{"kind": "feature_flag", "service": "flagd", "description": FLAG_CHANGE}]
    },
    "top_error_signatures": {"signatures": [{"count": 11, "template": LOG_LINE}]},
    "set_feature_flag": {
        "dry_run": True,
        "plan": {"flag": "paymentFailure", "from": "50%", "to": "off"},
    },
    "get_red_metrics": {"current": {"error_ratio": 0.0}},
}


class FakeToolbox:
    def __init__(self, overrides: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.overrides = overrides or {}

    async def __aenter__(self) -> "FakeToolbox":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def definitions(self) -> dict[str, dict[str, Any]]:
        return {
            name: {"name": name, "description": name, "input_schema": {"type": "object", "properties": {}}}
            for name in [*TOOL_RESULTS, "search_logs", "find_error_traces", "get_trace_summary",
                         "get_workload_status", "get_events", "get_resource_usage", "get_rollout_history",
                         "detect_change_point", "query_promql", "rollback_deployment", "restart_deployment",
                         "scale_deployment"]
        }  # fmt: skip

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        self.calls.append((name, arguments))
        result = self.overrides.get(name, TOOL_RESULTS.get(name, {"ok": True}))
        if callable(result):
            result = result(arguments)
        return ToolOutcome(json.dumps(result), False)


def tool_use(id_: str, name: str, payload: dict) -> dict:
    return {"type": "tool_use", "id": id_, "name": name, "input": payload}


class ScriptedLLM:
    """Answers like a well-behaved model. `bad_excerpt` makes investigators misquote."""

    def __init__(
        self,
        bad_excerpt: bool = False,
        fail_synthesis_once: bool = False,
        critic_verdicts: list[dict | Exception] | None = None,
    ) -> None:
        self.bad_excerpt = bad_excerpt
        self.fail_synthesis_once = fail_synthesis_once
        self.critic_verdicts = list(critic_verdicts or [])  # one per critic call, else accept
        self.critic_systems: list[str] = []
        self.calls: list[str] = []

    async def create(
        self, node: str, system: str, messages: list, tools: list, budget: Budget
    ) -> Reply:
        budget.check("llm")
        budget.llm_calls += 1
        self.calls.append(node)
        task = messages[0]["content"]
        last = messages[-1]["content"]
        if node == "triage":
            return Reply("tool_use", [tool_use("t1", "submit_plan", {
                "summary": "payment errors since 09:01", "focus_services": ["payment", "checkout"],
                "investigators": ["logs"], "initial_hypotheses": ["payment change"]})])  # fmt: skip
        if node == "investigator":
            domain_tool = (
                "list_recent_changes" if "feature-flag changes" in task else "top_error_signatures"
            )
            quote = FLAG_CHANGE if domain_tool == "list_recent_changes" else LOG_LINE
            if isinstance(last, str):  # first turn: gather evidence
                return Reply(
                    "tool_use", [tool_use(f"c-{domain_tool}", domain_tool, {"service": "payment"})]
                )
            excerpt = "something the tool never said" if self.bad_excerpt else quote
            return Reply("tool_use", [tool_use("s1", "submit_findings", {"evidence": [{
                "claim": quote, "source": "R1", "excerpt": excerpt, "service": "payment"}]})])  # fmt: skip
        if node == "synthesize":
            if self.fail_synthesis_once:
                self.fail_synthesis_once = False
                raise ConnectionError("model provider unreachable")
            return Reply("tool_use", [tool_use("y1", "submit_synthesis", {
                "timeline": ["09:01 flag changed", "09:02 errors"],
                "hypotheses": [
                    {"statement": "paymentFailure flag set to 50%", "root_cause_service": "payment",
                     "category": "config_or_flag_change", "confidence": 0.9, "supporting": ["E1", "E2", "E99"]},
                    {"statement": "made up", "root_cause_service": "cart", "category": "unknown",
                     "confidence": 0.1, "supporting": ["E42"]},
                ]})])  # fmt: skip
        if node == "critic":
            self.critic_systems.append(system)
            verdict = self.critic_verdicts.pop(0) if self.critic_verdicts else {"accept": True}
            if isinstance(verdict, Exception):
                raise verdict
            return Reply("tool_use", [tool_use("k1", "submit_verdict", verdict)])
        if node == "recommend":
            return Reply("tool_use", [tool_use("r1", "submit_action", {
                "action": "set_feature_flag", "arguments": {"flag": "paymentFailure", "variant": "off"},
                "rationale": "revert the flag", "expected_effect": "errors stop"})])  # fmt: skip
        if node == "postmortem":
            return Reply("tool_use", [tool_use("p1", "submit_postmortem", {
                "summary": "payment errors resolved by reverting the paymentFailure flag",
                "root_cause": "paymentFailure flag was set to 50%",
                "what_fixed_it": "reverted the flag to off; error rate returned to baseline",
                "evidence": ["E1", "E2"],
                "prevent": "alert on error-rate spikes immediately after a flag change"})])  # fmt: skip
        raise AssertionError(node)


CLEARED = "all alerts resolved during the investigation"


class FakeRecorder:
    """`clears_when` returning True plays the alerts resolving mid-investigation.

    `firing` is read by the `verify` node as the current firing-alert count."""

    def __init__(self, clears_when: Callable[[], bool] = lambda: False, firing: int = 0) -> None:
        self.events: list[tuple[str, dict]] = []
        self.statuses: list[tuple[str, str]] = []
        self.postmortems: list[tuple[str, str, list[str], str]] = []
        self.clears_when = clears_when
        self.firing = firing

    async def event(self, type_: str, payload: dict) -> None:
        self.events.append((type_, payload))

    async def stop_reason(self) -> str | None:
        return CLEARED if self.clears_when() else None

    async def set_incident_status(self, status: str, reason: str) -> None:
        self.statuses.append((status, reason))

    async def alerts_firing_count(self) -> int:
        return self.firing

    async def save_postmortem(
        self, incident_id: str, title: str, services: list[str], body: str
    ) -> None:
        self.postmortems.append((incident_id, title, services, body))


INCIDENT = {
    "id": "i-1",
    "title": "payment error rate above 5%",
    "services": ["payment", "checkout"],
    "alerts": [],
}


def run(llm: ScriptedLLM, toolbox: FakeToolbox, recorder: FakeRecorder, budget: Budget | None = None,
        saver: InMemorySaver | None = None, thread: str = "t", resume: bool = False,
        resume_with: dict | None = None, max_fix_attempts: int = 2,
        critic_enabled: bool = True) -> dict:  # fmt: skip
    graph = build_graph().compile(checkpointer=saver or InMemorySaver())
    deps = Deps(llm=llm, toolbox=toolbox, recorder=recorder,  # pyright: ignore[reportArgumentType]
                budget=budget or Budget(max_llm_calls=40, max_tool_calls=60, max_cost_usd=1.0),
                verify_timeout_s=0, verify_poll_s=0, max_fix_attempts=max_fix_attempts,
                critic_enabled=critic_enabled)  # fmt: skip
    config: RunnableConfig = {"configurable": {"thread_id": thread}}
    if resume_with is not None:
        graph_input = Command(resume=resume_with)
    elif resume:
        graph_input = None
    else:
        graph_input = {"incident": INCIDENT}
    return asyncio.run(graph.ainvoke(graph_input, config, context=deps))  # pyright: ignore[reportArgumentType]


def test_full_run_finds_the_flag_and_previews_the_revert() -> None:
    llm, toolbox, recorder = ScriptedLLM(), FakeToolbox(), FakeRecorder()
    saver = InMemorySaver()
    state = run(llm, toolbox, recorder, saver=saver)
    assert "report" not in state  # paused for approval
    assert "__interrupt__" in state
    assert ("awaiting_approval", "awaiting operator decision") in recorder.statuses
    # The fix was only previewed so far: the write tool was called with dry_run=True.
    assert (
        "set_feature_flag",
        {"flag": "paymentFailure", "variant": "off", "dry_run": True},
    ) in toolbox.calls
    # Triage asked for logs only; changes is always added.
    assert sorted(f["domain"] for f in state["findings"]) == ["changes", "logs"]
    assert [e[0] for e in recorder.events] == [
        "context_loaded", "triage_completed", "investigator_finished", "investigator_finished",
        "hypotheses_ranked", "critic_verdict", "action_proposed",
    ]  # fmt: skip

    state = run(
        llm, toolbox, recorder, saver=saver,
        resume_with={"action": "approve", "approval_token": "tok", "approved_by": "ops"},
    )  # fmt: skip
    report = state["report"]
    assert report["complete"] is True
    assert (report["root_cause_service"], report["category"]) == (
        "payment",
        "config_or_flag_change",
    )
    assert report["proposal"]["status"] == "executed"
    assert report["action_outcome"] == "resolved"
    assert report["postmortem"]["root_cause"]
    assert [p[:2] for p in recorder.postmortems] == [("i-1", "payment error rate above 5%")]
    # The approved fix was executed for real: dry_run=False, with the approval token.
    assert (
        "set_feature_flag",
        {"flag": "paymentFailure", "variant": "off", "dry_run": False, "approval_token": "tok"},
    ) in toolbox.calls
    assert ("mitigating", "executing the approved action") in recorder.statuses
    assert [e[0] for e in recorder.events] == [
        "context_loaded", "triage_completed", "investigator_finished", "investigator_finished",
        "hypotheses_ranked", "critic_verdict", "action_proposed",
        "action_executed", "verify_completed", "postmortem_written", "investigation_finished",
    ]  # fmt: skip


def test_rejecting_the_proposal_ends_the_run_without_executing_it() -> None:
    llm, toolbox, recorder = ScriptedLLM(), FakeToolbox(), FakeRecorder()
    saver = InMemorySaver()
    run(llm, toolbox, recorder, saver=saver)
    state = run(
        llm, toolbox, recorder, saver=saver, resume_with={"action": "reject", "reason": "not now"}
    )
    report = state["report"]
    assert report["complete"] is True
    assert report["proposal"]["status"] == "rejected"
    assert report["proposal"]["reason"] == "not now"
    assert report["action_outcome"] == "rejected"
    assert all(args.get("dry_run") is not False for _, args in toolbox.calls)
    assert "action_executed" not in [e[0] for e in recorder.events]


def test_asking_a_question_runs_a_second_investigation_round() -> None:
    llm, toolbox, recorder = ScriptedLLM(), FakeToolbox(), FakeRecorder()
    saver = InMemorySaver()
    run(llm, toolbox, recorder, saver=saver)
    state = run(
        llm, toolbox, recorder, saver=saver,
        resume_with={"action": "ask", "question": "what about the checkout service?"},
    )  # fmt: skip
    assert "report" not in state  # paused again, for the second proposal
    assert ("investigating", "answering an operator question") in recorder.statuses
    rounds = {f["round"] for f in state["findings"]}
    assert rounds == {0, 101}
    second_round = [
        p for t, p in recorder.events if t == "investigator_finished" and p["round"] == 101
    ]
    assert second_round and all(
        p["question"] == "what about the checkout service?" for p in second_round
    )
    assert [e[0] for e in recorder.events].count("action_proposed") == 2


def test_a_fix_that_does_not_resolve_the_incident_retries_then_gives_up() -> None:
    llm = ScriptedLLM()
    toolbox = FakeToolbox(overrides={"get_red_metrics": {"current": {"error_ratio": 0.5}}})
    recorder = FakeRecorder(firing=1)
    saver = InMemorySaver()
    run(llm, toolbox, recorder, saver=saver, max_fix_attempts=2)
    decision = {"action": "approve", "approval_token": "tok", "approved_by": "ops"}

    # First attempt: executed, not recovered, one retry left -> re-triages and re-proposes.
    state = run(llm, toolbox, recorder, saver=saver, resume_with=decision, max_fix_attempts=2)
    assert "report" not in state
    assert (
        "investigating",
        "the fix did not resolve the incident; re-triaging",
    ) in recorder.statuses

    # Second attempt: executed, still not recovered, attempts exhausted -> finalize as failed.
    state = run(llm, toolbox, recorder, saver=saver, resume_with=decision, max_fix_attempts=2)
    report = state["report"]
    assert report["complete"] is False
    assert report["halted"] == ["the fix did not resolve the incident; fix attempts exhausted (2)"]
    assert report["proposal"]["status"] == "executed"
    assert report["action_outcome"] == "not_resolved"
    assert "postmortem_written" not in [e[0] for e in recorder.events]
    executed = [e for t, e in recorder.events if t == "action_executed"]
    assert len(executed) == 2


def test_no_retry_when_the_budget_cannot_cover_another_round() -> None:
    llm = ScriptedLLM()
    toolbox = FakeToolbox(overrides={"get_red_metrics": {"current": {"error_ratio": 0.5}}})
    recorder = FakeRecorder(firing=1)
    budget = Budget(max_llm_calls=40, max_tool_calls=15, max_cost_usd=1.0)
    saver = InMemorySaver()
    run(llm, toolbox, recorder, budget=budget, saver=saver)
    decision = {"action": "approve", "approval_token": "tok", "approved_by": "ops"}
    state = run(llm, toolbox, recorder, budget=budget, saver=saver, resume_with=decision)

    report = state["report"]  # ends here instead of a re-triage whose investigators all fail
    assert report["halted"] == [
        "the fix did not resolve the incident; not enough investigation budget left to "
        "re-investigate"
    ]
    assert report["action_outcome"] == "not_resolved"
    assert [e[0] for e in recorder.events].count("triage_completed") == 1
    assert "investigator_failed" not in [e[0] for e in recorder.events]


def test_verify_checks_the_callers_when_the_root_cause_has_no_traffic() -> None:
    # An unreachable dependency serves nothing (no error ratio) while its callers fail.
    def red(arguments: dict) -> dict:
        if arguments["service"] == "payment":
            return {"current": {"error_ratio": None}}
        return {"current": {"error_ratio": 1.0}}

    llm, recorder = ScriptedLLM(), FakeRecorder(firing=0)
    toolbox = FakeToolbox(overrides={"get_red_metrics": red})
    budget = Budget(max_llm_calls=40, max_tool_calls=60, max_cost_usd=1.0)
    saver = InMemorySaver()
    run(llm, toolbox, recorder, budget=budget, saver=saver, max_fix_attempts=1)
    decision = {"action": "approve", "approval_token": "tok", "approved_by": "ops"}
    state = run(
        llm, toolbox, recorder, budget=budget, saver=saver, resume_with=decision,
        max_fix_attempts=1,
    )  # fmt: skip

    verified = next(p for t, p in recorder.events if t == "verify_completed")
    assert verified["recovered"] is False
    assert verified["error_ratios"] == {"payment": None, "checkout": 1.0}
    assert state["report"]["action_outcome"] == "not_resolved"
    # Verification polling does not spend the investigation's tool budget.
    polls = [c for c in toolbox.calls if c[0] == "get_red_metrics"]
    assert len(polls) == 2 and state["report"]["spend"]["tool_calls"] == len(toolbox.calls) - 2


def test_the_ranking_event_carries_the_evidence_its_citations_point_to() -> None:
    recorder = FakeRecorder()
    run(ScriptedLLM(), FakeToolbox(), recorder)
    ranked = next(p for t, p in recorder.events if t == "hypotheses_ranked")
    by_id = {e["id"]: e for e in ranked["evidence"]}
    cited = ranked["hypotheses"][0]["supporting"]
    assert cited and all(i in by_id for i in cited)
    assert by_id[cited[0]]["excerpt"] and by_id[cited[0]]["claim"]


def test_citations_of_unknown_evidence_are_dropped() -> None:
    state = run(ScriptedLLM(), FakeToolbox(), FakeRecorder())
    hypotheses = state["synthesis"]["hypotheses"]
    assert len(hypotheses) == 1  # the one citing only E42 had no real support
    assert hypotheses[0]["supporting"] == ["E1", "E2"]  # E99 removed


def test_misquoted_evidence_is_rejected_and_the_run_ends_incomplete() -> None:
    recorder = FakeRecorder()
    state = run(ScriptedLLM(bad_excerpt=True), FakeToolbox(), recorder)
    assert state["report"]["complete"] is False
    assert state["report"]["halted"] == ["no verified evidence was found"]
    finished = [p for t, p in recorder.events if t == "investigator_finished"]
    assert all(p["rejected"] == 1 and p["evidence"] == [] for p in finished)


def test_budget_exhaustion_ends_with_a_partial_report() -> None:
    budget = Budget(max_llm_calls=2, max_tool_calls=60, max_cost_usd=1.0)
    state = run(ScriptedLLM(), FakeToolbox(), FakeRecorder(), budget=budget)
    assert state["report"]["complete"] is False
    assert "LLM call budget (2) exhausted" in state["report"]["halted"][0]


def test_alerts_resolving_after_triage_skip_the_investigators() -> None:
    llm = ScriptedLLM()
    recorder = FakeRecorder(clears_when=lambda: "triage" in llm.calls)
    state = run(llm, FakeToolbox(), recorder)
    assert llm.calls == ["triage"]  # no investigator, synthesis, critic or recommend calls
    report = state["report"]
    assert report["complete"] is False
    assert report["halted"] == [CLEARED]  # once, though both investigators saw it
    assert [e[0] for e in recorder.events] == [
        "context_loaded", "triage_completed", "investigation_finished",
    ]  # fmt: skip


def test_alerts_resolving_during_investigation_stop_before_synthesis() -> None:
    llm = ScriptedLLM()
    recorder = FakeRecorder(clears_when=lambda: llm.calls.count("investigator") >= 4)
    state = run(llm, FakeToolbox(), recorder)
    assert "synthesize" not in llm.calls
    assert state["report"]["halted"] == [CLEARED]
    assert state["report"]["evidence_count"] == 2  # what was found is kept in the report


def test_alerts_resolving_after_synthesis_skip_the_recommendation() -> None:
    llm = ScriptedLLM()
    recorder = FakeRecorder(clears_when=lambda: "synthesize" in llm.calls)
    state = run(llm, FakeToolbox(), recorder)
    assert llm.calls[-1] == "synthesize"
    report = state["report"]
    assert (report["complete"], report["halted"]) == (False, [CLEARED])
    assert report["root_cause_service"] == "payment"  # the finding still stands
    assert report["proposal"] is None


def test_a_crashed_run_resumes_without_repeating_finished_steps() -> None:
    saver, llm, toolbox, recorder = (
        InMemorySaver(),
        ScriptedLLM(fail_synthesis_once=True),
        FakeToolbox(),
        FakeRecorder(),
    )
    with pytest.raises(ConnectionError):
        run(llm, toolbox, recorder, saver=saver)
    investigator_calls = llm.calls.count("investigator")

    state = run(llm, toolbox, recorder, saver=saver, resume=True)

    assert "report" not in state  # ran to the approval pause, not re-raising the old crash
    assert "__interrupt__" in state
    assert llm.calls.count("investigator") == investigator_calls  # not re-run
    assert llm.calls.count("triage") == 1


def test_results_are_labelled_and_a_wrong_citation_falls_back_to_the_quote() -> None:
    from oncall_agent.grounding import verify_findings
    from oncall_agent.loop import ToolCallRecord
    from oncall_agent.schemas import EvidenceItem, Findings

    calls = [
        ToolCallRecord("R1", "call_a", "get_red_metrics", {"service": "payment"}, '{"error_ratio": 0.5}', False),
        ToolCallRecord("R2", "call_b", "search_logs", {"service": "payment"}, "Payment request failed. Invalid token.", False),
    ]  # fmt: skip

    def item(source: str, excerpt: str) -> EvidenceItem:
        return EvidenceItem(claim="c", source=source, excerpt=excerpt, service="payment")

    findings = Findings(evidence=[
        item("R2", "payment request failed. invalid token"),  # right label
        item("get_red_metrics:5", '"error_ratio": 0.5'),  # invented id: resolved by the quote
        item("R1", "an invented sentence the tool never said"),  # right label, fake quote
        item("R1", "short"),  # too short to verify
    ])  # fmt: skip
    verified, rejected = verify_findings(findings, calls)
    assert [(v["source"], v["tool"]) for v in verified] == [
        ("R2", "search_logs"),
        ("R1", "get_red_metrics"),
    ]
    assert [r["reason"] for r in rejected] == [
        "excerpt not found in any tool result of this step",
        "excerpt too short to verify",
    ]


def test_model_sees_a_label_on_each_tool_result() -> None:
    from oncall_agent.llm import Reply
    from oncall_agent.loop import run_step
    from oncall_agent.schemas import Findings

    seen: list[list] = []

    class Llm:
        replies = iter([
            Reply("tool_use", [tool_use("u1", "top_error_signatures", {"service": "payment"})]),
            Reply("tool_use", [tool_use("u2", "submit_findings", {"evidence": []})]),
        ])  # fmt: skip

        async def create(self, node, system, messages, tools, budget):
            seen.append(list(messages))
            return next(self.replies)

    result = asyncio.run(run_step(
        llm=Llm(), node="investigator", system="s", task="t", output=Findings,  # pyright: ignore[reportArgumentType]
        submit_name="submit_findings", toolbox=FakeToolbox(), tool_names=["top_error_signatures"],  # pyright: ignore[reportArgumentType]
        max_tool_calls=3, budget=Budget(10, 10, 1.0),
    ))  # fmt: skip
    shown = seen[1][-1]["content"][0]["content"]
    assert shown.startswith("[R1 top_error_signatures]\n")
    assert result.calls[0].label == "R1"


def test_every_model_step_has_a_configured_model_and_effort() -> None:
    import inspect
    import re

    from oncall_agent import graph
    from oncall_agent.settings import AgentSettings

    used = set(re.findall(r'node="([a-z_]+)"', inspect.getsource(graph)))
    settings = AgentSettings()
    assert used <= set(settings.models())
    assert used <= set(settings.efforts())


def test_a_fix_that_would_change_nothing_is_not_put_up_for_approval() -> None:
    already = {"dry_run": True, "note": "already set", "plan": {"from": "off", "to": "off"}}
    recorder = FakeRecorder()
    state = run(ScriptedLLM(), FakeToolbox(overrides={"set_feature_flag": already}), recorder)
    report = state["report"]  # finished, no pause for approval
    assert report["proposal"]["status"] == "none"
    assert report["proposal"]["reason"] == "set_feature_flag would change nothing: already set"
    assert "awaiting_approval" not in [s for s, _ in recorder.statuses]


# ------------------------------------------------------------------ review
GAPS = {
    "accept": False,
    "problems": ["no trace shows the origin"],
    "gaps": [{"domain": "traces", "question": "Which span fails first?"}],
}


def verdicts(recorder: FakeRecorder) -> list[dict]:
    return [p for t, p in recorder.events if t == "critic_verdict"]


def test_after_the_follow_up_round_the_critic_really_reviews_the_final_answer() -> None:
    llm, recorder = ScriptedLLM(critic_verdicts=[GAPS, {"accept": True}]), FakeRecorder()
    state = run(llm, FakeToolbox(), recorder)

    first, final = verdicts(recorder)
    assert (first["outcome"], first["final"]) == ("gaps", False)
    assert (final["outcome"], final["final"]) == ("accepted", True)
    assert llm.calls.count("critic") == 2  # the second verdict is a model call, not a default
    assert "final review" in llm.critic_systems[1] and "final review" not in llm.critic_systems[0]
    assert {f["round"] for f in state["findings"]} == {0, 1}  # exactly one follow-up round


def test_a_final_review_with_concerns_still_proposes_and_reports_the_concerns() -> None:
    concerns = {"accept": False, "problems": ["the flag change is not shown to precede the errors"]}
    llm, recorder = ScriptedLLM(critic_verdicts=[GAPS, concerns]), FakeRecorder()
    saver = InMemorySaver()
    run(llm, FakeToolbox(), recorder, saver=saver)

    final = verdicts(recorder)[-1]
    assert (final["outcome"], final["final"], final["gaps"]) == ("concerns", True, [])
    assert "action_proposed" in [t for t, _ in recorder.events]  # the operator still decides

    state = run(llm, FakeToolbox(), recorder, saver=saver, resume_with={"action": "reject"})
    assert state["report"]["review"] == {
        "outcome": "concerns",
        "final": True,
        "problems": ["the flag change is not shown to precede the errors"],
    }


def test_a_review_that_fails_is_reported_as_skipped_not_accepted() -> None:
    from oncall_agent.llm import RefusalError

    recorder = FakeRecorder()
    run(ScriptedLLM(critic_verdicts=[RefusalError("refused")]), FakeToolbox(), recorder)
    (verdict,) = verdicts(recorder)
    assert verdict["outcome"] == "skipped" and verdict["problems"] == ["refused"]


def test_with_the_critic_disabled_no_review_runs() -> None:
    llm, recorder = ScriptedLLM(critic_verdicts=[GAPS]), FakeRecorder()
    run(llm, FakeToolbox(), recorder, critic_enabled=False)
    assert "critic" not in llm.calls
    (verdict,) = verdicts(recorder)
    assert verdict["outcome"] == "disabled"
    assert "action_proposed" in [t for t, _ in recorder.events]
