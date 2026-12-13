"""Retrieval quality with the real embedding model: paraphrased questions against the
shipped runbooks and two postmortems, keyword-only vs semantic ranking.

Opt-in (downloads the model, about 70 MB): ONCALL_EMBEDDING_TESTS=1 make test
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.orm import Session, sessionmaker

from oncall_common.db.models import Document, Incident
from oncall_common.db.session import transaction
from oncall_common.knowledge.runbooks import seed_runbooks
from oncall_tools.deps import Deps
from oncall_tools.embeddings import FastEmbedder
from oncall_tools.knowledge import search_runbooks, search_similar_incidents

pytestmark = pytest.mark.skipif(
    os.environ.get("ONCALL_EMBEDDING_TESTS") != "1", reason="set ONCALL_EMBEDDING_TESTS=1"
)

RUNBOOK_QUESTIONS = [
    ("customers can't pay for their orders, the card step is declined", "payment"),
    ("shopping basket actions error out and the key-value store keeps restarting", "cart"),
    ("item lookups fail for a single article and the database answers slowly", "product-catalog"),
    ("order events are not processed downstream and the backlog keeps growing", "kafka"),
    ("the suggestions service keeps getting killed for using too much memory", "recommendation"),
    ("a flood of visitors made the storefront slow but it is not failing", "frontend-traffic"),
    ("placing an order breaks right after a release that changed a service address", "checkout"),
    ("several services are alerting at once, where do I start", "general-triage"),
    # Exact identifiers, as they appear in logs, alerts and flag names.
    ("valkey-cart", "cart"),
    ("astronomy-db connection errors", "product-catalog"),
    ("OOMKilled", "recommendation"),
]
POSTMORTEMS = {
    "F01": "Payment Charge failed with 'Invalid token' for gold loyalty users after the "
    "paymentFailure flag was set to 50%. What fixed it: set paymentFailure to off; errors "
    "stopped within two minutes. Prevent: alert on error spikes right after flag changes.",
    "F02": "Checkout's PaymentService/Charge client failed DNS lookup for badAddress after "
    "the paymentUnreachable flag was turned on; checkout PlaceOrder errors propagated to "
    "frontend. What fixed it: paymentUnreachable off, then restart checkout.",
}
INCIDENT_QUESTIONS = [
    ("purchases rejected because of a bad token for premium members", "F01"),
    ("orders fail because the card service hostname cannot be resolved", "F02"),
    ("paymentUnreachable", "F02"),
    ("loyalty_level=gold Invalid token", "F01"),
]
IDENTIFIERS = {
    "valkey-cart",
    "astronomy-db connection errors",
    "OOMKilled",
    "paymentUnreachable",
    "loyalty_level=gold Invalid token",
}


def _deps(factory: sessionmaker[Session], embedder: Any) -> Deps:
    unused = cast(Any, None)
    return Deps(
        prom=unused, loki=unused, tempo=unused, kube=unused, sessions=factory,
        namespace="otel-demo", embedder=embedder,
    )  # fmt: skip


def _rank(found: list[str], expected: str) -> int | None:
    return found.index(expected) + 1 if expected in found else None


def test_semantic_retrieval_beats_keywords(factory: sessionmaker[Session]) -> None:
    incidents: dict[str, str] = {}
    with transaction(factory) as session:
        seed_runbooks(session)
        for name, body in POSTMORTEMS.items():
            opened = datetime.now(UTC) - timedelta(hours=1)
            incident = Incident(
                id=uuid.uuid4(), title=f"{name} incident", status="resolved",
                severity="critical", services=["payment"], thread_id=uuid.uuid4(),
                opened_at=opened, resolved_at=opened + timedelta(minutes=10),
            )  # fmt: skip
            session.add(incident)
            session.flush()
            session.add(Document(kind="postmortem", slug=f"incident-{incident.id}",
                                 title="Postmortem", services=["payment"], body=body))  # fmt: skip
            incidents[str(incident.id)] = name

    model = FastEmbedder("BAAI/bge-small-en-v1.5", os.environ.get("ONCALL_EMBEDDING_CACHE_DIR"))
    rows = []
    for mode, embedder in (("keyword", None), ("semantic", model)):
        deps = _deps(factory, embedder)
        for question, expected in RUNBOOK_QUESTIONS:
            try:
                found = [r["slug"] for r in search_runbooks(deps, question, 3)["runbooks"]]
            except ValueError:
                found = []
            rows.append((mode, question, expected, _rank(found, expected)))
        for question, expected in INCIDENT_QUESTIONS:
            result = search_similar_incidents(deps, "frontend", 3, query=question)
            found = [
                incidents.get(i["id"], "?") for i in result["incidents"]
                if "service" not in i["matched_by"]
            ]  # fmt: skip
            rows.append((mode, question, expected, _rank(found, expected)))

    def score(mode: str, kinds: set[bool]) -> tuple[float, float]:
        ranks = [r for m, q, _, r in rows if m == mode and (q in IDENTIFIERS) in kinds]
        return (
            sum(r == 1 for r in ranks) / len(ranks),
            sum(r is not None and r <= 3 for r in ranks) / len(ranks),
        )

    summary = {mode: score(mode, {True, False}) for mode in ("keyword", "semantic")}
    print("\nmode     questions    top-1  top-3")
    for mode in ("keyword", "semantic"):
        for label, kinds in (
            ("paraphrase", {False}),
            ("identifier", {True}),
            ("all", {True, False}),
        ):
            top1, top3 = score(mode, kinds)
            print(f"{mode:8} {label:11} {top1:5.0%}  {top3:5.0%}")
    for mode, question, expected, rank in rows:
        print(f"{mode:8} {rank or '-':>2}  {expected:16} {question}")

    assert summary["semantic"][0] >= summary["keyword"][0]
    assert summary["semantic"][1] >= 0.9
