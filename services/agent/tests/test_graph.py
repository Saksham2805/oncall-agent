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
}


class FakeToolbox:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self) -> "FakeToolbox":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def definitions(self) -> dict[str, dict[str, Any]]:
        return {
            name: {"name": name, "description": name, "input_schema": {"type": "object", "properties": {}}}
            for name in [*TOOL_RESULTS, "get_red_metrics", "search_logs", "find_error_traces", "get_trace_summary",
                         "get_workload_status", "get_events", "get_resource_usage", "get_rollout_history",
                         "detect_change_point", "query_promql", "rollback_deployment", "restart_deployment",
                         "scale_deployment"]
        }  # fmt: skip

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        self.calls.append((name, arguments))
        return ToolOutcome(json.dumps(TOOL_RESULTS.get(name, {"ok": True})), False)


def tool_use(id_: str, name: str, payload: dict) -> dict:
    return {"type": "tool_use", "id": id_, "name": name, "input": payload}


class ScriptedLLM:
    """Answers like a well-behaved model. `bad_excerpt` makes investigators misquote."""

    def __init__(self, bad_excerpt: bool = False, fail_synthesis_once: bool = False) -> None:
        self.bad_excerpt = bad_excerpt
        self.fail_synthesis_once = fail_synthesis_once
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
            return Reply("tool_use", [tool_use("k1", "submit_verdict", {"accept": True})])
        if node == "recommend":
            return Reply("tool_use", [tool_use("r1", "submit_action", {
                "action": "set_feature_flag", "arguments": {"flag": "paymentFailure", "variant": "off"},
                "rationale": "revert the flag", "expected_effect": "errors stop"})])  # fmt: skip
        raise AssertionError(node)


CLEARED = "all alerts resolved during the investigation"


class FakeRecorder:
    """`clears_when` returning True plays the alerts resolving mid-investigation."""

    def __init__(self, clears_when: Callable[[], bool] = lambda: False) -> None:
        self.events: list[tuple[str, dict]] = []
        self.clears_when = clears_when

    async def event(self, type_: str, payload: dict) -> None:
        self.events.append((type_, payload))

    async def stop_reason(self) -> str | None:
        return CLEARED if self.clears_when() else None


INCIDENT = {
    "id": "i-1",
    "title": "payment error rate above 5%",
    "services": ["payment", "checkout"],
    "alerts": [],
}


def run(llm: ScriptedLLM, toolbox: FakeToolbox, recorder: FakeRecorder, budget: Budget | None = None,
        saver: InMemorySaver | None = None, thread: str = "t", resume: bool = False) -> dict:  # fmt: skip
    graph = build_graph().compile(checkpointer=saver or InMemorySaver())
    deps = Deps(llm=llm, toolbox=toolbox, recorder=recorder,  # pyright: ignore[reportArgumentType]
                budget=budget or Budget(max_llm_calls=40, max_tool_calls=60, max_cost_usd=1.0))  # fmt: skip
    config: RunnableConfig = {"configurable": {"thread_id": thread}}
    return asyncio.run(
        graph.ainvoke(None if resume else {"incident": INCIDENT}, config, context=deps)
    )  # pyright: ignore[reportArgumentType]


def test_full_run_finds_the_flag_and_previews_the_revert() -> None:
    llm, toolbox, recorder = ScriptedLLM(), FakeToolbox(), FakeRecorder()
    state = run(llm, toolbox, recorder)
    report = state["report"]
    assert report["complete"] is True
    assert (report["root_cause_service"], report["category"]) == (
        "payment",
        "config_or_flag_change",
    )
    assert report["proposal"]["status"] == "proposed"
    assert report["proposal"]["preview"]["plan"]["to"] == "off"
    # The fix was only previewed: the write tool was called with dry_run=True.
    assert (
        "set_feature_flag",
        {"flag": "paymentFailure", "variant": "off", "dry_run": True},
    ) in toolbox.calls
    # Triage asked for logs only; changes is always added.
    assert sorted(f["domain"] for f in state["findings"]) == ["changes", "logs"]
    assert [e[0] for e in recorder.events] == [
        "context_loaded", "triage_completed", "investigator_finished", "investigator_finished",
        "hypotheses_ranked", "critic_verdict", "action_proposed", "investigation_finished",
    ]  # fmt: skip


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

    assert state["report"]["complete"] is True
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
