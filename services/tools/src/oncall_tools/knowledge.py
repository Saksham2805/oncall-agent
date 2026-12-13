"""Runbooks and past incidents, ranked by meaning.

Documents are ranked by vector similarity of their best chunk to the query; documents
that only match by keywords (Postgres full-text search) follow. Without an embedder the
keyword ranking is used alone. Fusing both rankings (Reciprocal Rank Fusion) was measured
and ranked worse: the OR-of-words keyword query matches most documents on common words,
so it outvoted close semantic calls, while the model already finds exact identifiers
(flag names, hostnames) that appear in the text. See tests/integration/test_retrieval_quality.py.

Chunks are derived from `documents` on read: before a search, documents that are new or
changed since they were last embedded are chunked and embedded again. Writers (the runbook
seed, the agent's postmortems) only write documents and never load a model.
"""

import hashlib
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from oncall_common.db.models import OUTCOME_STATUSES, Chunk, Document
from oncall_tools.analysis import require_name
from oncall_tools.chunking import chunk_document
from oncall_tools.deps import Deps
from oncall_tools.embeddings import Embedder

WORD = re.compile(r"[a-z0-9]{3,}")
CANDIDATES = 20


def _require_db(deps: Deps):
    if deps.sessions is None:
        raise ValueError("knowledge store not configured")
    return deps.sessions


def _tsquery(query: str) -> str | None:
    words = list(dict.fromkeys(WORD.findall(query.lower())))[:12]
    return " | ".join(words) if words else None  # any word may match; more matches rank higher


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# ---------------------------------------------------------------- indexing


def sync_chunks(session: Session, embedder: Embedder, kind: str) -> int:
    """(Re)embed documents of `kind` whose text or embedding model changed; returns how many.
    Serialized with a transaction-level lock so concurrent searches don't collide."""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtext('oncall-chunks'))"))
    documents = session.execute(
        select(Document.id, Document.title, Document.body).where(Document.kind == kind)
    ).all()
    indexed: dict[uuid.UUID, list[tuple[str, str]]] = {}
    for doc_id, digest, model in session.execute(
        select(Chunk.document_id, Chunk.content_sha256, Chunk.embedding_model)
        .join(Document, Document.id == Chunk.document_id)
        .where(Document.kind == kind)
        .order_by(Chunk.document_id, Chunk.ordinal)
    ):
        indexed.setdefault(doc_id, []).append((digest, model))

    stale = []
    for doc in documents:
        chunks = chunk_document(doc.title, doc.body)
        wanted = [(_sha256(c), embedder.model) for c in chunks]
        if indexed.get(doc.id) != wanted:
            stale.append((doc.id, chunks))
    if not stale:
        return 0
    vectors = iter(embedder.embed_documents([c for _, chunks in stale for c in chunks]))
    for doc_id, chunks in stale:
        session.execute(delete(Chunk).where(Chunk.document_id == doc_id))
        session.add_all(
            Chunk(
                document_id=doc_id,
                ordinal=i,
                content=content,
                content_sha256=_sha256(content),
                embedding=next(vectors),
                embedding_model=embedder.model,
            )
            for i, content in enumerate(chunks)
        )
    return len(stale)


# ---------------------------------------------------------------- ranking


@dataclass
class Match:
    document_id: uuid.UUID
    matched_by: list[str] = field(default_factory=list)
    best_chunk: str | None = None
    similarity: float | None = None


def combine(semantic: Sequence[uuid.UUID], keyword: Sequence[uuid.UUID]) -> list[Match]:
    """Semantic order first, then keyword-only matches; `matched_by` records both."""
    matches = {doc_id: Match(doc_id, ["semantic"]) for doc_id in semantic}
    for doc_id in keyword:
        matches.setdefault(doc_id, Match(doc_id)).matched_by.append("keyword")
    return list(matches.values())


def _vector_ranking(
    session: Session, embedder: Embedder, kind: str, query: str
) -> list[tuple[uuid.UUID, str, float]]:
    """(document id, best chunk, cosine similarity) for the closest documents of `kind`."""
    distance = Chunk.embedding.cosine_distance(embedder.embed_query(query))
    rows = session.execute(
        select(Chunk.document_id, Chunk.content, distance.label("distance"))
        .join(Document, Document.id == Chunk.document_id)
        .where(Document.kind == kind, Chunk.embedding_model == embedder.model)
        .order_by(distance)
        .limit(CANDIDATES * 3)
    ).all()
    best: dict[uuid.UUID, tuple[uuid.UUID, str, float]] = {}
    for doc_id, content, dist in rows:
        best.setdefault(doc_id, (doc_id, content, round(1 - float(dist), 3)))
    return list(best.values())[:CANDIDATES]


def _keyword_ranking(session: Session, kind: str, query: str) -> list[uuid.UUID]:
    tsquery = _tsquery(query)
    if tsquery is None:
        return []
    rows = session.execute(
        text(
            """
            SELECT id FROM documents, to_tsquery('english', :q) AS q
            WHERE kind = :kind AND search @@ q
            ORDER BY ts_rank_cd(search, q) DESC LIMIT :limit
            """
        ),
        {"q": tsquery, "kind": kind, "limit": CANDIDATES},
    ).all()
    return [r.id for r in rows]


def rank_documents(deps: Deps, kind: str, query: str) -> list[Match]:
    factory = _require_db(deps)
    with factory() as session, session.begin():
        keyword = _keyword_ranking(session, kind, query)
        vector = []
        if deps.embedder is not None:
            sync_chunks(session, deps.embedder, kind)
            vector = _vector_ranking(session, deps.embedder, kind, query)
    matches = combine([v[0] for v in vector], keyword)
    by_id = {doc_id: (content, similarity) for doc_id, content, similarity in vector}
    for match in matches:
        if match.document_id in by_id:
            match.best_chunk, match.similarity = by_id[match.document_id]
    return matches


# ---------------------------------------------------------------- tools


def search_runbooks(deps: Deps, query: str, limit: int = 3) -> dict[str, Any]:
    if deps.embedder is None and _tsquery(query) is None:
        raise ValueError("query needs at least one word of 3+ letters")
    matches = rank_documents(deps, "runbook", query)[: max(1, min(limit, 5))]
    with _require_db(deps)() as session:
        docs = {
            d.id: d
            for d in session.scalars(
                select(Document).where(Document.id.in_([m.document_id for m in matches]))
            )
        }
    return {
        "query": query,
        "runbooks": [
            {
                "slug": docs[m.document_id].slug,
                "title": docs[m.document_id].title,
                "services": list(docs[m.document_id].services),
                "content": m.best_chunk or docs[m.document_id].body[:1500],
                "matched_by": m.matched_by,
                "similarity": m.similarity,
            }
            for m in matches
            if m.document_id in docs
        ],
    }


INCIDENT_COLUMNS = """
    SELECT i.id, i.title, i.services, i.status, i.opened_at, i.resolved_at,
           d.id AS document_id, d.body
    FROM incidents i
    LEFT JOIN documents d ON d.kind = 'postmortem' AND d.slug = 'incident-' || i.id
"""


def _incident(row: Any, excerpt: str | None, matched_by: list[str], similarity: float | None):
    return {
        "id": str(row.id),
        "title": row.title,
        "services": list(row.services),
        "status": row.status,
        "opened_at": row.opened_at.isoformat(timespec="seconds"),
        "duration_minutes": round((row.resolved_at - row.opened_at).total_seconds() / 60, 1)
        if row.resolved_at
        else None,
        "postmortem_excerpt": excerpt or (row.body[:500] if row.body else None),
        "matched_by": matched_by,
        "similarity": similarity,
    }


def search_similar_incidents(
    deps: Deps, service: str, limit: int = 5, query: str | None = None
) -> dict[str, Any]:
    """With a query: past incidents whose postmortem matches it (by meaning or keywords, on
    any service), then the service's other past incidents, newest first. Without a query:
    the service's past incidents, newest first."""
    require_name(service)
    limit = max(1, min(limit, 10))
    closed = list(OUTCOME_STATUSES)
    results: list[dict[str, Any]] = []
    if query:
        matches = rank_documents(deps, "postmortem", query)
        with _require_db(deps)() as session:
            rows = {
                r.document_id: r
                for r in session.execute(
                    text(INCIDENT_COLUMNS + " WHERE d.id = ANY(:ids) AND i.status = ANY(:closed)"),
                    {"ids": [m.document_id for m in matches], "closed": closed},
                )
            }
        for m in matches:
            if m.document_id in rows and len(results) < limit:
                results.append(
                    _incident(rows[m.document_id], m.best_chunk, m.matched_by, m.similarity)
                )
    if len(results) < limit:
        seen = [r["id"] for r in results]
        with _require_db(deps)() as session:
            rows = session.execute(
                text(
                    INCIDENT_COLUMNS
                    + """ WHERE :service = ANY(i.services) AND i.status = ANY(:closed)
                          AND NOT (i.id::text = ANY(:seen))
                          ORDER BY i.opened_at DESC LIMIT :limit"""
                ),
                {"service": service, "closed": closed, "seen": seen, "limit": limit - len(seen)},
            ).all()
        results.extend(_incident(r, None, ["service"], None) for r in rows)
    return {"service": service, "query": query, "incidents": results}
