"""Semantic + keyword search over runbooks and postmortems on real Postgres with pgvector.

A deterministic fake embedder (hashed bag of words) stands in for the model, so texts that
share words are close; the real model is exercised in services/tools/tests.
"""

import hashlib
import math
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from oncall_common.db.models import EMBEDDING_DIM, Chunk, Document, Incident
from oncall_common.db.session import transaction
from oncall_tools.deps import Deps
from oncall_tools.knowledge import search_runbooks, search_similar_incidents, sync_chunks


class HashEmbedder:
    def __init__(self, model: str = "hash-v1") -> None:
        self.model = model
        self.calls = 0

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIM
        for word in re.findall(r"[a-z]{3,}", text.lower()):
            vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % EMBEDDING_DIM] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


def deps(factory: sessionmaker[Session], embedder: HashEmbedder | None) -> Deps:
    unused = cast(Any, None)
    return Deps(
        prom=unused, loki=unused, tempo=unused, kube=unused, sessions=factory,
        namespace="otel-demo", embedder=embedder,
    )  # fmt: skip


def add_document(factory: sessionmaker[Session], kind: str, slug: str, title: str, body: str):
    with transaction(factory) as session:
        session.add(Document(kind=kind, slug=slug, title=title, services=[], body=body))


def add_incident(
    factory: sessionmaker[Session], title: str, services: list[str], postmortem: str | None,
    opened_minutes_ago: int = 60,
) -> uuid.UUID:  # fmt: skip
    opened = datetime.now(UTC) - timedelta(minutes=opened_minutes_ago)
    with transaction(factory) as session:
        incident = Incident(
            id=uuid.uuid4(), title=title, status="resolved", severity="critical",
            services=services, thread_id=uuid.uuid4(), opened_at=opened,
            resolved_at=opened + timedelta(minutes=10),
        )  # fmt: skip
        session.add(incident)
        session.flush()
        if postmortem:
            session.add(
                Document(
                    kind="postmortem",
                    slug=f"incident-{incident.id}",
                    title="Postmortem",
                    services=services,
                    body=postmortem,
                )
            )
        return incident.id


def chunk_count(factory: sessionmaker[Session]) -> int:
    with factory() as session:
        return session.scalar(select(func.count()).select_from(Chunk)) or 0


def sync(factory: sessionmaker[Session], embedder: HashEmbedder, kind: str = "runbook") -> int:
    with transaction(factory) as session:
        return sync_chunks(session, embedder, kind)


def test_chunks_follow_their_documents(factory: sessionmaker[Session]) -> None:
    embedder = HashEmbedder()
    add_document(factory, "runbook", "cart", "Cart errors", "Redis connection refused.")
    add_document(factory, "runbook", "payment", "Payment errors", "Invalid token on charge.")

    assert sync(factory, embedder) == 2
    assert sync(factory, embedder) == 0  # nothing changed: no embedding work
    assert embedder.calls == 1

    with transaction(factory) as session:
        doc = session.scalars(select(Document).where(Document.slug == "cart")).one()
        doc.body = "Valkey connection refused after a restart."
    assert sync(factory, embedder) == 1  # only the edited document

    assert sync(factory, HashEmbedder("hash-v2")) == 2  # another model: everything again

    with transaction(factory) as session:
        session.delete(session.scalars(select(Document).where(Document.slug == "cart")).one())
    assert chunk_count(factory) == 1  # removed with their document


def test_runbooks_are_ranked_by_both_meaning_and_keywords(factory: sessionmaker[Session]) -> None:
    add_document(factory, "runbook", "cart", "Cart errors", "Redis connection refused in cart.")
    add_document(
        factory, "runbook", "payment", "Payment errors",
        "Charges fail with invalid token. Check the paymentFailure feature flag.",
    )  # fmt: skip

    result = search_runbooks(deps(factory, HashEmbedder()), "charges fail invalid token", 2)

    top = result["runbooks"][0]
    assert top["slug"] == "payment"
    assert top["matched_by"] == ["semantic", "keyword"]
    assert top["content"].startswith("Payment errors")
    assert 0 < top["similarity"] <= 1


def test_without_an_embedder_search_is_keyword_only(factory: sessionmaker[Session]) -> None:
    add_document(factory, "runbook", "payment", "Payment errors", "Invalid token on charge.")
    result = search_runbooks(deps(factory, None), "invalid token", 3)
    assert [(r["slug"], r["matched_by"]) for r in result["runbooks"]] == [("payment", ["keyword"])]
    assert chunk_count(factory) == 0
    with pytest.raises(ValueError, match="3\\+ letters"):
        search_runbooks(deps(factory, None), "a b", 3)


def test_similar_incidents_match_postmortems_on_other_services_first(
    factory: sessionmaker[Session],
) -> None:
    flag = add_incident(
        factory, "payment error rate above 5%", ["payment"],
        "Payment charges failed with invalid token. What fixed it: paymentFailure flag off.",
    )  # fmt: skip
    add_incident(factory, "cart latency", ["cart"], "Redis was slow after a restart.")
    older = add_incident(factory, "checkout errors", ["checkout"], None, opened_minutes_ago=600)
    newer = add_incident(factory, "checkout timeouts", ["checkout"], None, opened_minutes_ago=30)

    result = search_similar_incidents(
        deps(factory, HashEmbedder()), "checkout", 4, query="orders fail, invalid token on charge"
    )

    ids = [i["id"] for i in result["incidents"]]
    assert ids[0] == str(flag)  # a payment postmortem, though the incident is on checkout
    assert "semantic" in result["incidents"][0]["matched_by"]
    assert "paymentFailure" in result["incidents"][0]["postmortem_excerpt"]
    assert ids[-2:] == [str(newer), str(older)]  # then checkout's own, newest first
    assert result["incidents"][-1]["matched_by"] == ["service"]


def test_similar_incidents_without_a_query_list_the_service_newest_first(
    factory: sessionmaker[Session],
) -> None:
    old = add_incident(factory, "checkout errors", ["checkout"], "x", opened_minutes_ago=600)
    new = add_incident(factory, "checkout timeouts", ["checkout"], None, opened_minutes_ago=30)
    add_incident(factory, "cart latency", ["cart"], "y")
    result = search_similar_incidents(deps(factory, HashEmbedder()), "checkout", 5)
    assert [i["id"] for i in result["incidents"]] == [str(new), str(old)]
    assert result["incidents"][1]["postmortem_excerpt"] == "x"
