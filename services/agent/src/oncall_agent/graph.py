# Keys in State are filled in graph order (plan after triage, synthesis after synthesize, ...),
# so a node only reads keys its predecessors wrote; pyright cannot see that ordering.
# pyright: reportTypedDictNotRequiredAccess=false
"""The investigation as a LangGraph state machine.

    load_context -> triage -> investigators (parallel) -> synthesize -> critic
                                   ^                                     |
                                   +---- targeted follow-up (gaps) <-----+
                                                                         v
                                                      recommend -> finalize

Checkpointed after every step (Postgres), so a crashed run resumes where it stopped.
Model steps that fail, refuse, or exhaust the budget do not crash the run: they add a
reason to `halted` and the run ends with a partial, clearly marked report.

Every step that would spend model calls first asks whether the incident still needs
investigating (alerts still firing, incident not closed or merged). If not it halts the
same way, so a flapping alert costs at most the step already in flight.
"""

import json
import operator
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Send

from oncall_agent import prompts
from oncall_agent.budget import Budget, BudgetExceededError
from oncall_agent.grounding import verify_findings
from oncall_agent.llm import LLM, RefusalError
from oncall_agent.loop import StepFailedError, run_step
from oncall_agent.recorder import Recorder
from oncall_agent.schemas import (
    DOMAINS,
    ActionChoice,
    CriticVerdict,
    Findings,
    Synthesis,
    TriagePlan,
)
from oncall_agent.toolbox import Toolbox

STOPPING = (BudgetExceededError, RefusalError, StepFailedError)


@dataclass
class Deps:
    llm: LLM
    toolbox: Toolbox
    budget: Budget
    recorder: Recorder
    max_tool_calls_per_investigator: int = 6
    max_critic_loops: int = 1


class State(TypedDict, total=False):
    incident: dict[str, Any]
    context: dict[str, Any]
    plan: dict[str, Any]
    findings: Annotated[list[dict[str, Any]], operator.add]
    halted: Annotated[list[str], operator.add]
    evidence: list[dict[str, Any]]
    synthesis: dict[str, Any]
    verdict: dict[str, Any]
    loops: int
    proposal: dict[str, Any]
    report: dict[str, Any]


def _dump(value: Any) -> str:
    return json.dumps(value, indent=1, default=str)


async def _tool(deps: Deps, name: str, arguments: dict[str, Any]) -> Any:
    """A tool call made by the graph itself (not a model), still budgeted and audited."""
    try:
        deps.budget.check("tool")
    except BudgetExceededError as exc:
        return {"error": str(exc)}
    deps.budget.tool_calls += 1
    outcome = await deps.toolbox.call(name, arguments)
    try:
        return {"error": outcome.text} if outcome.is_error else json.loads(outcome.text)
    except ValueError:
        return {"text": outcome.text}


async def _stopped(deps: Deps) -> State | None:
    """A halting state update if the incident no longer needs investigating."""
    reason = await deps.recorder.stop_reason()
    return {"halted": [reason]} if reason else None


# ---------------------------------------------------------------- nodes


async def load_context(state: State, runtime: Runtime[Deps]) -> State:
    deps, incident = runtime.context, state["incident"]
    services = incident["services"][:3]
    runbooks = await _tool(
        deps, "search_runbooks", {"query": " ".join([incident["title"], *services]), "limit": 2}
    )
    similar = await _tool(deps, "search_similar_incidents", {"service": services[0], "limit": 3})
    dependencies = {
        s: await _tool(deps, "get_service_dependencies", {"service": s}) for s in services
    }
    context = {"runbooks": runbooks, "similar_incidents": similar, "dependencies": dependencies}
    await deps.recorder.event(
        "context_loaded",
        {
            "runbooks": [r.get("title") for r in (runbooks.get("runbooks") or [])],
            "similar_incidents": len(similar.get("incidents") or []),
        },
    )
    return {"context": context, "loops": 0}


async def triage(state: State, runtime: Runtime[Deps]) -> State:
    deps = runtime.context
    if stopped := await _stopped(deps):
        return stopped
    task = f"Incident:\n{_dump(state['incident'])}\n\nContext:\n{_dump(state['context'])}"
    try:
        step = await run_step(
            llm=deps.llm,
            node="triage",
            system=prompts.TRIAGE,
            task=task,
            output=TriagePlan,
            submit_name="submit_plan",
            toolbox=None,
            tool_names=[],
            max_tool_calls=0,
            budget=deps.budget,
        )
        plan = step.output
    except BudgetExceededError as exc:
        return {"halted": [str(exc)]}
    except (RefusalError, StepFailedError) as exc:  # fall back to a full sweep rather than stop
        plan = TriagePlan(
            summary=f"Triage unavailable ({exc}); investigating everything.",
            focus_services=state["incident"]["services"],
            investigators=list(DOMAINS),
            initial_hypotheses=[],
        )
    if "changes" not in plan.investigators:  # cheap and the most common cause
        plan.investigators.append("changes")
    await deps.recorder.event("triage_completed", plan.model_dump())
    return {"plan": plan.model_dump()}


async def investigate(payload: dict[str, Any], runtime: Runtime[Deps]) -> State:
    deps, domain = runtime.context, payload["domain"]
    if stopped := await _stopped(deps):
        skipped = {"domain": domain, "round": payload["round"], "verified": [], "rejected": []}
        return {"findings": [{**skipped, "notes": "skipped"}], **stopped}
    question = payload.get("question")
    task = (
        f"Incident:\n{_dump(payload['incident'])}\n\nTriage plan:\n{_dump(payload['plan'])}\n\n"
        + (f"Answer this specific question: {question}\n\n" if question else "")
        + f"Your focus: {prompts.INVESTIGATORS[domain]}\n"
        f"Use at most {deps.max_tool_calls_per_investigator} tool calls.\n\n"
        f"{prompts.INVESTIGATOR_RULES}"
    )
    try:
        step = await run_step(
            llm=deps.llm,
            node="investigator",
            system=prompts.COMMON,
            task=task,
            output=Findings,
            submit_name="submit_findings",
            toolbox=deps.toolbox,
            tool_names=prompts.DOMAIN_TOOLS[domain],
            max_tool_calls=deps.max_tool_calls_per_investigator,
            budget=deps.budget,
        )
    except STOPPING as exc:
        await deps.recorder.event("investigator_failed", {"domain": domain, "reason": str(exc)})
        halted = [str(exc)] if isinstance(exc, BudgetExceededError) else []
        return {
            "findings": [
                {
                    "domain": domain,
                    "round": payload["round"],
                    "verified": [],
                    "rejected": [],
                    "notes": f"failed: {exc}",
                }
            ],
            "halted": halted,
        }
    verified, rejected = verify_findings(step.output, step.calls)
    await deps.recorder.event(
        "investigator_finished",
        {
            "domain": domain,
            "round": payload["round"],
            "question": question,
            "tool_calls": len(step.calls),
            "evidence": [e["claim"] for e in verified][:5],
            "rejected": len(rejected),
            "rejected_examples": [
                {"reason": r["reason"], "excerpt": r["excerpt"][:120]} for r in rejected[:2]
            ],
        },
    )
    return {
        "findings": [
            {
                "domain": domain,
                "round": payload["round"],
                "verified": verified,
                "rejected": rejected,
                "notes": step.output.notes,
            }
        ]
    }


async def synthesize(state: State, runtime: Runtime[Deps]) -> State:
    deps = runtime.context
    order = {d: i for i, d in enumerate(DOMAINS)}
    evidence = []
    for f in sorted(
        state.get("findings", []), key=lambda f: (f["round"], order.get(f["domain"], 99))
    ):
        for item in f["verified"]:
            evidence.append({"id": f"E{len(evidence) + 1}", "domain": f["domain"], **item})
    if stopped := await _stopped(deps):
        return {"evidence": evidence, **stopped}
    if not evidence:
        return {"evidence": [], "halted": ["no verified evidence was found"]}
    task = (
        f"Incident:\n{_dump(state['incident'])}\n\nTriage summary: {state['plan']['summary']}\n\n"
        "Evidence (verified against tool results):\n"
        + _dump(
            [
                {k: e[k] for k in ("id", "domain", "service", "claim", "excerpt", "observed_at")}
                for e in evidence
            ]
        )
    )
    try:
        step = await run_step(
            llm=deps.llm,
            node="synthesize",
            system=prompts.SYNTHESIZE,
            task=task,
            output=Synthesis,
            submit_name="submit_synthesis",
            toolbox=None,
            tool_names=[],
            max_tool_calls=0,
            budget=deps.budget,
        )
    except STOPPING as exc:
        return {"evidence": evidence, "halted": [f"synthesis failed: {exc}"]}
    synthesis = enforce_citations(step.output, {e["id"] for e in evidence})
    if not synthesis.hypotheses:
        return {"evidence": evidence, "halted": ["no hypothesis was supported by cited evidence"]}
    await deps.recorder.event(
        "hypotheses_ranked",
        {
            "hypotheses": [h.model_dump() for h in synthesis.hypotheses[:3]],
            "timeline": synthesis.timeline,
        },
    )
    return {"evidence": evidence, "synthesis": synthesis.model_dump()}


def enforce_citations(synthesis: Synthesis, known: set[str]) -> Synthesis:
    """Drop citations of unknown evidence, then hypotheses left without support."""
    kept = []
    for h in synthesis.hypotheses:
        h.supporting = [e for e in h.supporting if e in known]
        h.contradicting = [e for e in h.contradicting if e in known]
        if h.supporting:
            kept.append(h)
    synthesis.hypotheses = kept
    return synthesis


async def critic(state: State, runtime: Runtime[Deps]) -> State:
    deps = runtime.context
    if stopped := await _stopped(deps):
        return stopped
    if state.get("loops", 0) >= deps.max_critic_loops:
        verdict = CriticVerdict(accept=True, problems=["review loop limit reached"], gaps=[])
    else:
        task = f"Hypotheses:\n{_dump(state['synthesis'])}\n\nEvidence:\n{_dump(state['evidence'])}"
        try:
            step = await run_step(
                llm=deps.llm,
                node="critic",
                system=prompts.CRITIC,
                task=task,
                output=CriticVerdict,
                submit_name="submit_verdict",
                toolbox=None,
                tool_names=[],
                max_tool_calls=0,
                budget=deps.budget,
            )
            verdict = step.output
        except STOPPING as exc:
            verdict = CriticVerdict(accept=True, problems=[f"review skipped: {exc}"], gaps=[])
    await deps.recorder.event("critic_verdict", verdict.model_dump())
    loops = state.get("loops", 0) + (0 if verdict.accept or not verdict.gaps else 1)
    return {"verdict": verdict.model_dump(), "loops": loops}


async def recommend(state: State, runtime: Runtime[Deps]) -> State:
    deps = runtime.context
    if stopped := await _stopped(deps):
        return {**stopped, "proposal": {"status": "none", "reason": stopped["halted"][0]}}
    definitions = await deps.toolbox.definitions()
    actions = {
        name: {
            "description": d["description"],
            "parameters": list(d["input_schema"].get("properties", {})),
        }
        for name, d in definitions.items()
        if name
        in ("rollback_deployment", "restart_deployment", "scale_deployment", "set_feature_flag")
    }
    top = state["synthesis"]["hypotheses"][0]
    cited = [e for e in state["evidence"] if e["id"] in top["supporting"]]
    task = (
        f"Most likely root cause:\n{_dump(top)}\n\nSupporting evidence:\n{_dump(cited)}\n\n"
        "Available actions (names and values in arguments must come from the evidence):\n"
        f"{_dump(actions)}"
    )
    try:
        step = await run_step(
            llm=deps.llm,
            node="recommend",
            system=prompts.RECOMMEND,
            task=task,
            output=ActionChoice,
            submit_name="submit_action",
            toolbox=None,
            tool_names=[],
            max_tool_calls=0,
            budget=deps.budget,
        )
    except STOPPING as exc:
        return {"proposal": {"status": "none", "reason": f"recommendation failed: {exc}"}}
    choice = step.output
    if choice.action == "none":
        proposal = {"status": "none", "reason": choice.rationale}
    else:
        preview = await _tool(deps, choice.action, {**choice.arguments, "dry_run": True})
        proposal = {
            "status": "invalid" if "error" in preview else "proposed",
            "action": choice.action,
            "arguments": choice.arguments,
            "rationale": choice.rationale,
            "expected_effect": choice.expected_effect,
            "preview": preview,
        }
    await deps.recorder.event("action_proposed", proposal)
    return {"proposal": proposal}


async def finalize(state: State, runtime: Runtime[Deps]) -> State:
    deps = runtime.context
    hypotheses = (state.get("synthesis") or {}).get("hypotheses") or []
    top = hypotheses[0] if hypotheses else None
    halted = list(dict.fromkeys(state.get("halted", [])))  # parallel investigators repeat it
    report = {
        "complete": not halted,
        "halted": halted,
        "root_cause_service": top["root_cause_service"] if top else None,
        "category": top["category"] if top else None,
        "confidence": top["confidence"] if top else None,
        "summary": top["statement"] if top else "No supported root cause found.",
        "alternatives": [h["statement"] for h in hypotheses[1:3]],
        "proposal": state.get("proposal"),
        "evidence_count": len(state.get("evidence") or []),
        "spend": deps.budget.snapshot(),
    }
    await deps.recorder.event("investigation_finished", report)
    return {"report": report}


# ---------------------------------------------------------------- routing


def to_investigators(state: State) -> list[Send] | str:
    if state.get("halted"):
        return "finalize"
    plan = state["plan"]
    base = {"incident": state["incident"], "plan": plan, "round": 0, "question": None}
    return [
        Send("investigate", {**base, "domain": d}) for d in dict.fromkeys(plan["investigators"])
    ]


def after_investigators(state: State) -> str:
    return "finalize" if state.get("halted") else "synthesize"


def after_synthesis(state: State) -> str:
    return "finalize" if state.get("halted") or not state.get("synthesis") else "critic"


def after_critic(state: State) -> list[Send] | str:
    if state.get("halted"):
        return "finalize"
    verdict = state["verdict"]
    if verdict["accept"] or not verdict["gaps"]:
        return "recommend"
    base = {"incident": state["incident"], "plan": state["plan"], "round": state["loops"]}
    return [
        Send("investigate", {**base, "domain": g["domain"], "question": g["question"]})
        for g in verdict["gaps"][:3]
    ]


def build_graph() -> StateGraph[State, Deps, State, State]:
    graph = StateGraph(State, context_schema=Deps)
    graph.add_node("load_context", load_context)
    graph.add_node("triage", triage)
    graph.add_node("investigate", investigate)  # pyright: ignore[reportArgumentType]
    graph.add_node("synthesize", synthesize)
    graph.add_node("critic", critic)
    graph.add_node("recommend", recommend)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "load_context")
    graph.add_edge("load_context", "triage")
    graph.add_conditional_edges("triage", to_investigators, ["investigate", "finalize"])
    graph.add_conditional_edges("investigate", after_investigators, ["synthesize", "finalize"])
    graph.add_conditional_edges("synthesize", after_synthesis, ["critic", "finalize"])
    graph.add_conditional_edges("critic", after_critic, ["investigate", "recommend", "finalize"])
    graph.add_edge("recommend", "finalize")
    graph.add_edge("finalize", END)
    return graph
