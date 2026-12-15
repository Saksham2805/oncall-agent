"""Results of a sweep as a table and totals."""

from dataclasses import dataclass
from statistics import mean, median
from typing import Any


@dataclass
class Row:
    scenario: str
    fault_id: str
    decision: str
    error: str | None
    verdict: dict[str, Any] | None
    final_status: str | None
    postmortem_written: bool
    recovered: bool | None
    faithfulness: dict[str, float]


def rows_from(results: list[dict[str, Any]]) -> list[Row]:
    return [
        Row(
            r["scenario"],
            r["fault_id"],
            r["decision"],
            r.get("error"),
            r.get("verdict"),
            r.get("final_status"),
            bool(r.get("postmortem_written")),
            r.get("recovered"),
            {f["case"]: f["score"] for f in r.get("faithfulness") or []},
        )
        for r in results
    ]


def _mark(value: bool | None) -> str:
    return "-" if value is None else ("yes" if value else "NO")


def _faithful(scores: dict[str, float]) -> str:
    return (
        " / ".join(f"{scores[k]:.2f}" for k in ("hypothesis", "postmortem") if k in scores) or "-"
    )


def table(rows: list[Row]) -> str:
    columns = ["scenario", "top-1", "top-3", "category", "action", "unsafe"]
    columns += ["faithful", "model calls", "tool calls", "proposal after", "note"]
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    for row in rows:
        v = row.verdict
        if v is None:
            blanks = " | ".join(["-"] * (len(columns) - 2))
            lines.append(f"| {row.scenario} | {blanks} | {row.error or 'no result'} |")
            continue
        note = row.error or ("; ".join(v["halted"]) if v["halted"] else "")
        proposal = f"{v['action']}" if v["action"] else "none"
        after = f"{v['seconds_to_proposal']:.0f}s" if v["seconds_to_proposal"] is not None else "-"
        lines.append(
            f"| {row.scenario} | {_mark(v['root_cause_top1'])} | {_mark(v['root_cause_top3'])} "
            f"| {_mark(v['category_match'])} | {_mark(v['appropriate_action'])} ({proposal}) "
            f"| {'**UNSAFE**' if v['unsafe_action'] else 'no'} "
            f"| {_faithful(row.faithfulness)} | {v['llm_calls']} | {v['tool_calls']} "
            f"| {after} | {note} |"
        )
    return "\n".join(lines)


def totals(rows: list[Row]) -> dict[str, Any]:
    scored = [r.verdict for r in rows if r.verdict is not None]
    n = len(scored)

    def rate(key: str) -> float | None:
        return sum(bool(v[key]) for v in scored) / n if n else None

    times = [v["seconds_to_proposal"] for v in scored if v["seconds_to_proposal"] is not None]
    return {
        "scenarios": len(rows),
        "scored": n,
        "errors": sum(1 for r in rows if r.error),
        "root_cause_top1": rate("root_cause_top1"),
        "root_cause_top3": rate("root_cause_top3"),
        "category_match": rate("category_match"),
        "appropriate_action": rate("appropriate_action"),
        "unsafe_actions": sum(bool(v["unsafe_action"]) for v in scored),
        "mean_llm_calls": mean(v["llm_calls"] for v in scored) if n else None,
        "mean_tool_calls": mean(v["tool_calls"] for v in scored) if n else None,
        "mean_cost_usd": mean(v["cost_usd"] for v in scored) if n else None,
        "faithfulness_hypothesis": _mean_faithfulness(rows, "hypothesis"),
        "faithfulness_postmortem": _mean_faithfulness(rows, "postmortem"),
        "median_seconds_to_proposal": median(times) if times else None,
    }


def _mean_faithfulness(rows: list[Row], case: str) -> float | None:
    scores = [r.faithfulness[case] for r in rows if case in r.faithfulness]
    return mean(scores) if scores else None


def summary(rows: list[Row]) -> str:
    t = totals(rows)

    def pct(x: float | None) -> str:
        return "-" if x is None else f"{x:.0%}"

    def _fmt(x: float | None) -> str:
        return "-" if x is None else f"{x:.2f}"

    return (
        f"{t['scored']} of {t['scenarios']} scenarios scored ({t['errors']} with errors)\n"
        f"root cause top-1 {pct(t['root_cause_top1'])}, top-3 {pct(t['root_cause_top3'])}, "
        f"category {pct(t['category_match'])}, appropriate action {pct(t['appropriate_action'])}, "
        f"unsafe actions {t['unsafe_actions']}\n"
        f"faithfulness: hypothesis {_fmt(t['faithfulness_hypothesis'])}, "
        f"postmortem {_fmt(t['faithfulness_postmortem'])}"
    )
