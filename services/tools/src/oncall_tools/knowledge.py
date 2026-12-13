"""Runbooks and past incidents, both via Postgres full-text search on `documents`. Real
embeddings/ANN search are a later fast-follow; the tool interface would stay the same."""

import re
from typing import Any

from sqlalchemy import text

from oncall_common.db.models import OUTCOME_STATUSES
from oncall_tools.analysis import require_name
from oncall_tools.deps import Deps

WORD = re.compile(r"[a-z0-9]{3,}")


def _require_db(deps: Deps):
    if deps.sessions is None:
        raise ValueError("knowledge store not configured")
    return deps.sessions


def search_runbooks(deps: Deps, query: str, limit: int = 3) -> dict[str, Any]:
    words = list(dict.fromkeys(WORD.findall(query.lower())))[:12]
    if not words:
        raise ValueError("query needs at least one word of 3+ letters")
    tsquery = " | ".join(words)  # any word may match; ranking prefers documents matching more
    with _require_db(deps)() as session:
        rows = session.execute(
            text(
                """
                SELECT slug, title, services, body, ts_rank_cd(search, q) AS rank
                FROM documents, to_tsquery('english', :q) AS q
                WHERE kind = 'runbook' AND search @@ q
                ORDER BY rank DESC LIMIT :limit
                """
            ),
            {"q": tsquery, "limit": max(1, min(limit, 5))},
        ).all()
    return {
        "query": query,
        "runbooks": [
            {
                "slug": r.slug,
                "title": r.title,
                "services": list(r.services),
                "content": r.body[:1500],
            }
            for r in rows
        ],
    }


def search_similar_incidents(deps: Deps, service: str, limit: int = 5) -> dict[str, Any]:
    require_name(service)
    with _require_db(deps)() as session:
        rows = session.execute(
            text(
                """
                SELECT i.id, i.title, i.services, i.status, i.opened_at, i.resolved_at, d.body
                FROM incidents i
                LEFT JOIN documents d
                    ON d.kind = 'postmortem' AND d.slug = 'incident-' || i.id
                WHERE :service = ANY(i.services) AND i.status = ANY(:closed_statuses)
                ORDER BY i.opened_at DESC LIMIT :limit
                """
            ),
            {
                "service": service,
                "limit": max(1, min(limit, 10)),
                "closed_statuses": list(OUTCOME_STATUSES),
            },
        ).all()
    return {
        "service": service,
        "incidents": [
            {
                "id": str(r.id),
                "title": r.title,
                "services": list(r.services),
                "status": r.status,
                "opened_at": r.opened_at.isoformat(timespec="seconds"),
                "duration_minutes": round((r.resolved_at - r.opened_at).total_seconds() / 60, 1)
                if r.resolved_at
                else None,
                "postmortem_excerpt": r.body[:500] if r.body else None,
            }
            for r in rows
        ],
    }
