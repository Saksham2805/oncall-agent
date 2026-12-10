"""Log tools over Loki. The demo exports logs via OTLP: streams are labelled service_name and
carry detected_level and trace_id as structured metadata."""

import json
import re
from typing import Any

from oncall_tools.analysis import LogEntry, group_templates, iso, require_name
from oncall_tools.deps import Deps

PROBLEM_LEVELS = "(?i)(error|err|warn|warning|fatal|critical|crit)"
MAX_LINES = 2000


def _entries(streams: list[dict[str, Any]]) -> list[LogEntry]:
    entries = []
    for stream in streams:
        labels = stream.get("stream", {})
        level = labels.get("detected_level") or labels.get("severity_text") or ""
        trace_id = labels.get("trace_id") or None
        for ts_ns, line, *_ in stream.get("values", []):
            entries.append(LogEntry(ts=int(ts_ns) / 1e9, line=line, level=level, trace_id=trace_id))
    return entries


def top_error_signatures(
    deps: Deps, service: str, minutes: int = 15, limit: int = 10
) -> dict[str, Any]:
    require_name(service)
    m = deps.window(minutes)
    end = deps.now()
    query = f'{{service_name="{service}"}} | detected_level=~"{PROBLEM_LEVELS}"'
    entries = _entries(deps.loki.query_range(query, end - m * 60, end, limit=MAX_LINES))
    return {
        "service": service,
        "minutes": m,
        "problem_lines": len(entries),
        "truncated": len(entries) >= MAX_LINES,
        "signatures": group_templates(entries, limit=max(1, min(limit, 20))),
    }


def search_logs(
    deps: Deps, service: str, text: str, minutes: int = 15, limit: int = 30
) -> dict[str, Any]:
    require_name(service)
    if not text or len(text) > 200:
        raise ValueError("text must be 1-200 characters")
    m = deps.window(minutes)
    end = deps.now()
    pattern = json.dumps("(?i)" + re.escape(text))  # RE2-compatible, quoted as a LogQL string
    query = f'{{service_name="{service}"}} |~ {pattern}'
    entries = _entries(
        deps.loki.query_range(query, end - m * 60, end, limit=max(1, min(limit, 100)))
    )
    entries.sort(key=lambda e: e.ts, reverse=True)
    return {
        "service": service,
        "matches": [
            {
                "ts": iso(e.ts),
                "level": e.level,
                "trace_id": e.trace_id,
                "line": e.line.strip()[:300],
            }
            for e in entries
        ],
    }
