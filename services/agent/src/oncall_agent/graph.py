# Keys in State are filled in graph order (plan after triage, synthesis after synthesize, ...),
# so a node only reads keys its predecessors wrote; pyright cannot see that ordering.
# pyright: reportTypedDictNotRequiredAccess=false
"""The investigation as a LangGraph state machine.

    load_context -> triage -> investigators (parallel) -> synthesize -> critic
                                   ^                                      |
                                   +------- targeted follow-up (gaps) ----+
                                                                          v
                                                       recommend -> [no action] -> finalize

From recommend, when an action is proposed:

    await_decision (pauses for a human)
      reject -> finalize
      ask     -> investigate, with the operator's question (loops back above)
      approve -> execute -> verify
                   recovered                  -> postmortem -> finalize
                   not recovered, retries left -> investigate (loops back above)
                   attempts exhausted          -> finalize

Checkpointed after every step (Postgres), so a crashed run resumes where it stopped, and
so a pause for human approval can last indefinitely with nothing kept running: a pause
uses LangGraph's `interrupt()`, which ends this invocation cleanly (no error, no process
left waiting), and a later decision resumes the same checkpoint with `Command(resume=)`.

Model steps that fail, refuse, or exhaust the budget do not crash the run: they add a
reason to `halted` and the run ends with a partial, clearly marked report.

Every step that would spend model calls first asks whether the incident still needs
investigating (alerts still firing, incident not closed or merged). If not it halts the
same way, so a flapping alert costs at most the step already in flight.
"""

import asyncio
import json
import operator
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Send, interrupt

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
    FinalVerdict,
    Findings,
    Postmortem,
    Synthesis,
    TriagePlan,
)
from oncall_agent.toolbox import Toolbox

STOPPING = (BudgetExceededError, RefusalError, StepFailedError)
WRITE_ACTIONS = (
    "rollback_deployment",
    "restart_deployment",
    "scale_deployment",
    "set_feature_flag",
)


@dataclass
class Deps:
    llm: LLM
    toolbox: Toolbox
    budget: Budget
    recorder: Recorder
    max_tool_calls_per_investigator: int = 6
    max_critic_loops: int = 1
    critic_enabled: bool = True
    verify_timeout_s: int = 180
    verify_poll_s: int = 20
    verify_error_ratio_max: float = 0.02
    max_fix_attempts: int = 2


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
    ask_rounds: int
    proposal: dict[str, Any]
    decision: dict[str, Any]
    fix_attempts: int
    recovered: bool
    retry: bool
    verify_detail: dict[str, Any]
    postmortem: dict[str, Any]
    report: dict[str, Any]


def _dump(value: Any) -> str:
    return json.dumps(value, indent=1, default=str)


async def _tool(deps: Deps, name: str, arguments: dict[str, Any], budgeted: bool = True) -> Any:
    """A tool call made by the graph itself (not a model). Always audited by the gateway;
    `budgeted=False` is for fixed, bounded polling that should not eat the model's budget."""
    if budgeted:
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
    summaries = [a.get("summary") or a.get("alertname") or "" for a in incident.get("alerts", [])]
    query = ". ".join(dict.fromkeys(s for s in [incident["title"], *summaries] if s))
    runbooks = await _tool(
        deps, "search_runbooks", {"query": " ".join([query, *services]), "limit": 2}
    )
    similar = await _tool(
        deps, "search_similar_incidents", {"service": services[0], "limit": 3, "query": query}
    )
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
            "evidence": [_evidence_view(e) for e in evidence],
        },
    )
    return {"evidence": evidence, "synthesis": synthesis.model_dump()}


def _evidence_view(item: dict[str, Any]) -> dict[str, Any]:
    """What a reader needs to check a citation (E12) without the tool results themselves."""
    return {
        "id": item["id"],
        "domain": item["domain"],
        "service": item.get("service"),
        "claim": item["claim"],
        "excerpt": item["excerpt"][:400],
    }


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
    """Reviews the ranked hypotheses. Until the follow-up limit it may send targeted questions
    back to investigators; after it, a final review that can only accept or raise concerns.
    Concerns do not stop the proposal: they are shown to the operator who approves it.

    `outcome` says what actually happened, so a review that did not run is never shown as an
    acceptance: accepted, gaps, concerns, skipped (the review failed) or disabled."""
    deps = runtime.context
    if stopped := await _stopped(deps):
        return stopped
    final = state.get("loops", 0) >= deps.max_critic_loops
    if not deps.critic_enabled:
        verdict, outcome = CriticVerdict(accept=True, problems=[], gaps=[]), "disabled"
    else:
        task = f"Hypotheses:\n{_dump(state['synthesis'])}\n\nEvidence:\n{_dump(state['evidence'])}"
        try:
            step = await run_step(
                llm=deps.llm,
                node="critic",
                system=prompts.CRITIC_FINAL if final else prompts.CRITIC,
                task=task,
                output=FinalVerdict if final else CriticVerdict,
                submit_name="submit_verdict",
                toolbox=None,
                tool_names=[],
                max_tool_calls=0,
                budget=deps.budget,
            )
            out = step.output
            verdict = CriticVerdict(
                accept=out.accept, problems=out.problems, gaps=getattr(out, "gaps", [])
            )
            outcome = "accepted" if verdict.accept else ("gaps" if verdict.gaps else "concerns")
        except STOPPING as exc:
            verdict, outcome = CriticVerdict(accept=True, problems=[str(exc)], gaps=[]), "skipped"
    record = {**verdict.model_dump(), "final": final, "outcome": outcome}
    await deps.recorder.event("critic_verdict", record)
    loops = state.get("loops", 0) + (1 if outcome == "gaps" else 0)
    return {"verdict": record, "loops": loops}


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
        if name in WRITE_ACTIONS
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
        if "error" in preview:
            status = "invalid"
        elif preview.get("note") == "already set":  # approving it would change nothing
            status = "none"
        else:
            status = "proposed"
        proposal = {
            "status": status,
            **(
                {"reason": f"{choice.action} would change nothing: already set"}
                if status == "none"
                else {}
            ),
            "action": choice.action,
            "arguments": choice.arguments,
            "rationale": choice.rationale,
            "expected_effect": choice.expected_effect,
            "preview": preview,
        }
    await deps.recorder.event("action_proposed", proposal)
    return {"proposal": proposal}


async def await_decision(state: State, runtime: Runtime[Deps]) -> State:
    """Pauses the run until an operator approves, rejects, or asks a question.

    `set_incident_status` is idempotent (a no-op once the incident is already at that
    status), which matters here: resuming an interrupt re-runs this node from the top, so
    anything before `interrupt()` runs more than once. `recorder.event()` is not idempotent
    (it always inserts), so none is called in this node — the node reached next (execute,
    finalize, or a fresh investigate round) logs its own event, as every node already does.
    """
    deps = runtime.context
    await deps.recorder.set_incident_status("awaiting_approval", "awaiting operator decision")
    decision = interrupt({"incident_id": state["incident"]["id"], "proposal": state["proposal"]})
    update: State = {"decision": decision}
    action = decision.get("action")
    if action == "reject":
        update["proposal"] = {
            **state["proposal"],
            "status": "rejected",
            "reason": decision.get("reason") or "rejected by the operator",
        }
    elif action == "ask":
        update["ask_rounds"] = state.get("ask_rounds", 0) + 1
        await deps.recorder.set_incident_status("investigating", "answering an operator question")
    return update


async def execute(state: State, runtime: Runtime[Deps]) -> State:
    deps = runtime.context
    proposal = state["proposal"]
    if stopped := await _stopped(deps):
        return {
            **stopped,
            "proposal": {**proposal, "status": "skipped", "reason": stopped["halted"][0]},
        }
    await deps.recorder.set_incident_status("mitigating", "executing the approved action")
    decision = state["decision"]
    fix_attempts = state.get("fix_attempts", 0) + 1
    result = await _tool(
        deps,
        proposal["action"],
        {
            **proposal["arguments"],
            "dry_run": False,
            "approval_token": decision.get("approval_token"),
        },
    )
    if isinstance(result, dict) and "error" in result:
        await deps.recorder.event(
            "action_execution_failed", {"action": proposal["action"], "error": result["error"]}
        )
        return {
            "proposal": {**proposal, "status": "execution_failed"},
            "fix_attempts": fix_attempts,
            "halted": [f"executing {proposal['action']} failed: {result['error']}"],
        }
    await deps.recorder.event(
        "action_executed",
        {
            "action": proposal["action"],
            "arguments": proposal["arguments"],
            "approved_by": decision.get("approved_by"),
            "result": result,
        },
    )
    return {"proposal": {**proposal, "status": "executed"}, "fix_attempts": fix_attempts}


async def verify(state: State, runtime: Runtime[Deps]) -> State:
    """Polls for recovery after an executed fix: no firing alerts and a low error ratio on
    the root-cause service and the services the incident is about. The root cause alone is
    not enough: a dependency that is unreachable has no traffic, so no error ratio at all,
    while its callers keep failing. Absolute, not relative to baseline, so it doesn't
    depend on each fault's own numbers; bounded so one investigation can't poll forever."""
    deps = runtime.context
    root = state["synthesis"]["hypotheses"][0]["root_cause_service"]
    services = list(dict.fromkeys([root, *state["incident"]["services"]]))[:4]
    elapsed, detail, recovered = 0, {}, False
    while True:
        firing = await deps.recorder.alerts_firing_count()
        ratios = {}
        for service in services:
            # A short window: a longer one stays dragged up by the fault's own errors for
            # minutes after it's actually fixed, since they're still inside the average.
            metrics = await _tool(
                deps, "get_red_metrics", {"service": service, "window_minutes": 2}, budgeted=False
            )
            ratios[service] = (metrics.get("current") or {}).get("error_ratio")
        measured = [r for r in ratios.values() if r is not None]
        worst = max(measured) if measured else None
        detail = {"alerts_firing": firing, "error_ratios": ratios, "elapsed_s": elapsed}
        recovered = firing == 0 and (worst is None or worst <= deps.verify_error_ratio_max)
        if recovered or elapsed >= deps.verify_timeout_s:
            break
        await asyncio.sleep(deps.verify_poll_s)
        elapsed += deps.verify_poll_s
    retry, reason = False, None
    if not recovered:
        if state.get("fix_attempts", 0) >= deps.max_fix_attempts:
            reason = f"fix attempts exhausted ({deps.max_fix_attempts})"
        elif not _can_afford_a_round(deps, len(state["plan"]["investigators"])):
            reason = "not enough investigation budget left to re-investigate"
        else:
            retry = True
    if retry:
        await deps.recorder.set_incident_status(
            "investigating", "the fix did not resolve the incident; re-triaging"
        )
    await deps.recorder.event(
        "verify_completed", {"recovered": recovered, "retry": retry, "reason": reason, **detail}
    )
    update: State = {"recovered": recovered, "verify_detail": detail, "retry": retry}
    if reason:
        update["halted"] = [f"the fix did not resolve the incident; {reason}"]
    return update


def _can_afford_a_round(deps: Deps, investigators: int) -> bool:
    """Enough budget for every investigator to use its tool allowance, plus a model call
    each, then synthesis, review and a new recommendation."""
    budget = deps.budget
    tools_left = budget.max_tool_calls - budget.tool_calls
    llm_left = budget.max_llm_calls - budget.llm_calls
    return (
        budget.exhausted is None
        and tools_left >= investigators * deps.max_tool_calls_per_investigator
        and llm_left >= investigators * 2 + 3
    )


async def postmortem(state: State, runtime: Runtime[Deps]) -> State:
    deps = runtime.context
    top = state["synthesis"]["hypotheses"][0]
    task = (
        f"Incident:\n{_dump(state['incident'])}\n\nRoot cause:\n{_dump(top)}\n\n"
        f"Action taken:\n{_dump(state['proposal'])}\n\nEvidence:\n{_dump(state['evidence'])}\n\n"
        f"Verification:\n{_dump(state.get('verify_detail'))}"
    )
    try:
        step = await run_step(
            llm=deps.llm,
            node="postmortem",
            system=prompts.POSTMORTEM,
            task=task,
            output=Postmortem,
            submit_name="submit_postmortem",
            toolbox=None,
            tool_names=[],
            max_tool_calls=0,
            budget=deps.budget,
        )
    except STOPPING as exc:
        return {"halted": [f"postmortem failed: {exc}"]}
    post = step.output.model_dump()
    body = (
        f"{post['summary']}\n\nRoot cause: {post['root_cause']}\n"
        f"What fixed it: {post['what_fixed_it']}\nTo prevent a recurrence: {post['prevent']}"
    )
    incident = state["incident"]
    await deps.recorder.save_postmortem(
        incident["id"], incident["title"], incident["services"], body
    )
    await deps.recorder.event("postmortem_written", post)
    return {"postmortem": post}


async def finalize(state: State, runtime: Runtime[Deps]) -> State:
    deps = runtime.context
    hypotheses = (state.get("synthesis") or {}).get("hypotheses") or []
    top = hypotheses[0] if hypotheses else None
    halted = list(dict.fromkeys(state.get("halted", [])))  # parallel investigators repeat it
    proposal = state.get("proposal")
    outcome = "none"
    if proposal:
        status = proposal.get("status")
        if status == "executed":
            outcome = "resolved" if state.get("recovered") else "not_resolved"
        elif status in ("rejected", "execution_failed", "skipped"):
            outcome = status
    report = {
        "complete": not halted,
        "halted": halted,
        "root_cause_service": top["root_cause_service"] if top else None,
        "category": top["category"] if top else None,
        "confidence": top["confidence"] if top else None,
        "summary": top["statement"] if top else "No supported root cause found.",
        "alternatives": [h["statement"] for h in hypotheses[1:3]],
        "proposal": proposal,
        "action_outcome": outcome,
        "postmortem": state.get("postmortem"),
        "review": {
            k: (state.get("verdict") or {}).get(k) for k in ("outcome", "final", "problems")
        },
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


def after_recommend(state: State) -> str:
    return "await_decision" if state["proposal"].get("status") == "proposed" else "finalize"


def after_decision(state: State) -> list[Send] | str:
    decision = state["decision"]
    action = decision.get("action")
    if action == "approve":
        return "execute"
    if action == "ask":
        # A fixed offset keeps this round's number clear of the original round (0) and any
        # critic-gap rounds (small integers), which just affects display ordering.
        base = {
            "incident": state["incident"],
            "plan": state["plan"],
            "round": 100 + state.get("ask_rounds", 1),
        }
        question = decision.get("question") or "The operator asked a follow-up question."
        return [
            Send("investigate", {**base, "domain": d, "question": question})
            for d in dict.fromkeys(state["plan"]["investigators"])
        ]
    return "finalize"  # reject


def after_execute(state: State) -> str:
    return "finalize" if state.get("halted") else "verify"


def after_verify(state: State) -> list[Send] | str:
    if state.get("recovered"):
        return "postmortem"
    if state.get("retry"):
        proposal = state["proposal"]
        note = (
            f"The applied fix ({proposal['action']} {proposal['arguments']}) did not "
            "resolve the incident. Re-investigate."
        )
        base = {
            "incident": state["incident"],
            "plan": state["plan"],
            "round": 200 + state.get("fix_attempts", 1),
        }
        return [
            Send("investigate", {**base, "domain": d, "question": note})
            for d in dict.fromkeys(state["plan"]["investigators"])
        ]
    return "finalize"


def build_graph() -> StateGraph[State, Deps, State, State]:
    graph = StateGraph(State, context_schema=Deps)
    graph.add_node("load_context", load_context)
    graph.add_node("triage", triage)
    graph.add_node("investigate", investigate)  # pyright: ignore[reportArgumentType]
    graph.add_node("synthesize", synthesize)
    graph.add_node("critic", critic)
    graph.add_node("recommend", recommend)
    graph.add_node("await_decision", await_decision)
    graph.add_node("execute", execute)
    graph.add_node("verify", verify)
    graph.add_node("postmortem", postmortem)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "load_context")
    graph.add_edge("load_context", "triage")
    graph.add_conditional_edges("triage", to_investigators, ["investigate", "finalize"])
    graph.add_conditional_edges("investigate", after_investigators, ["synthesize", "finalize"])
    graph.add_conditional_edges("synthesize", after_synthesis, ["critic", "finalize"])
    graph.add_conditional_edges("critic", after_critic, ["investigate", "recommend", "finalize"])
    graph.add_conditional_edges("recommend", after_recommend, ["await_decision", "finalize"])
    graph.add_conditional_edges(
        "await_decision", after_decision, ["execute", "investigate", "finalize"]
    )
    graph.add_conditional_edges("execute", after_execute, ["verify", "finalize"])
    graph.add_conditional_edges("verify", after_verify, ["postmortem", "investigate", "finalize"])
    graph.add_edge("postmortem", "finalize")
    graph.add_edge("finalize", END)
    return graph
