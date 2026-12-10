"""Pure analysis helpers. No I/O: everything here is unit-tested directly."""

import base64
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# ---------------------------------------------------------------- change points


def find_change_point(
    points: Sequence[tuple[float, float]], min_segment: int = 3
) -> dict[str, Any] | None:
    """Single most likely shift in the mean of a series (best split by between-segment variance).

    Returns None when the series is too short or flat. ``ratio`` compares after/before means;
    ``score`` is the share of total variance the split explains (0..1), a confidence proxy.
    """
    values = [v for _, v in points]
    n = len(values)
    if n < 2 * min_segment:
        return None
    total_mean = sum(values) / n
    total_ss = sum((v - total_mean) ** 2 for v in values)
    if total_ss == 0:
        return None
    best_k, best_gain = -1, 0.0
    prefix = [0.0]
    for v in values:
        prefix.append(prefix[-1] + v)
    for k in range(min_segment, n - min_segment + 1):
        left_mean = prefix[k] / k
        right_mean = (prefix[n] - prefix[k]) / (n - k)
        gain = k * (n - k) / n * (left_mean - right_mean) ** 2
        if gain > best_gain:
            best_k, best_gain = k, gain
    if best_k < 0:
        return None
    before = prefix[best_k] / best_k
    after = (prefix[n] - prefix[best_k]) / (n - best_k)
    return {
        "changed_at": iso(points[best_k][0]),
        "before_mean": round(before, 6),
        "after_mean": round(after, 6),
        "direction": "up" if after > before else "down",
        "ratio": round(after / before, 3) if before else None,
        "score": round(best_gain / total_ss, 3),
    }


def iso(unix_ts: float) -> str:
    return datetime.fromtimestamp(unix_ts, UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------- log templates

_MASKS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
        "<uuid>",
    ),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"\b(?:0x)?[0-9a-fA-F]{12,}\b"), "<hex>"),
    (re.compile(r"\b\d+(?:\.\d+)?(?:ms|s|m|h|%|ns|us|µs)?\b"), "<num>"),
]


def build_template(line: str, max_len: int = 200) -> str:
    """Collapse the variable parts of a log line so repeats of one message group together."""
    template = line.strip()
    for pattern, token in _MASKS:
        template = pattern.sub(token, template)
    template = re.sub(r"\s+", " ", template)
    return template[:max_len]


@dataclass
class LogEntry:
    ts: float
    line: str
    level: str = ""
    trace_id: str | None = None


def group_templates(
    entries: Iterable[LogEntry], limit: int = 10, example_len: int = 300
) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for entry in entries:
        key = build_template(entry.line)
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "template": key,
                "count": 0,
                "levels": set(),
                "first_seen": entry.ts,
                "last_seen": entry.ts,
                "example": entry.line.strip()[:example_len],
                "trace_ids": [],
            }
        group["count"] += 1
        if entry.level:
            group["levels"].add(entry.level.lower())
        group["first_seen"] = min(group["first_seen"], entry.ts)
        group["last_seen"] = max(group["last_seen"], entry.ts)
        if (
            entry.trace_id
            and len(group["trace_ids"]) < 3
            and entry.trace_id not in group["trace_ids"]
        ):
            group["trace_ids"].append(entry.trace_id)
    ranked = sorted(groups.values(), key=lambda g: g["count"], reverse=True)[:limit]
    return [
        {
            **g,
            "levels": sorted(g["levels"]),
            "first_seen": iso(g["first_seen"]),
            "last_seen": iso(g["last_seen"]),
        }
        for g in ranked
    ]


# ---------------------------------------------------------------- traces


def _attr_value(value: dict[str, Any]) -> Any:
    for key in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if key in value:
            return value[key]
    return None


def _attrs(items: Iterable[dict[str, Any]] | None) -> dict[str, Any]:
    return {a["key"]: _attr_value(a.get("value", {})) for a in items or []}


def _span_id(raw: str | None) -> str | None:
    """OTLP JSON carries ids base64-encoded; normalize to hex."""
    if not raw:
        return None
    try:
        return base64.b64decode(raw).hex()
    except ValueError:
        return raw


def summarize_trace(trace: dict[str, Any], max_spans: int = 40) -> dict[str, Any]:
    """Condense an OTLP trace: per-service error counts, the spans where errors originate
    (failing spans with no failing child), their messages, and non-default flag evaluations."""
    spans: list[dict[str, Any]] = []
    for resource_spans in trace.get("resourceSpans", []):
        service = _attrs(resource_spans.get("resource", {}).get("attributes")).get(
            "service.name", "unknown"
        )
        for scope in resource_spans.get("scopeSpans", []):
            for raw in scope.get("spans", []):
                status = raw.get("status", {})
                events = raw.get("events", [])
                message = status.get("message")
                if not message:
                    for event in events:
                        if event.get("name") == "exception":
                            message = _attrs(event.get("attributes")).get("exception.message")
                            break
                flags = []
                for event in events:
                    if event.get("name") == "feature_flag.evaluation":
                        a = _attrs(event.get("attributes"))
                        if a.get("feature_flag.result.variant") not in (None, "off", "false"):
                            flags.append(
                                f"{a.get('feature_flag.key')}={a.get('feature_flag.result.variant')}"
                            )
                start = int(raw.get("startTimeUnixNano", 0))
                spans.append(
                    {
                        "id": _span_id(raw.get("spanId")),
                        "parent": _span_id(raw.get("parentSpanId")),
                        "service": service,
                        "name": raw.get("name", ""),
                        "start_ns": start,
                        "duration_ms": round(
                            (int(raw.get("endTimeUnixNano", start)) - start) / 1e6, 2
                        ),
                        "error": status.get("code") == "STATUS_CODE_ERROR",
                        "message": (message or "")[:300] or None,
                        "flags": flags,
                    }
                )
    if not spans:
        return {"span_count": 0, "services": {}, "error_origins": [], "spans": []}

    # An error origin is a failing span with no failing descendant at any depth. Checking
    # only direct children is not enough: an HTTP 4xx marks the client span as failed but
    # not the server span, so the chain of failures can skip a level.
    parent_of = {s["id"]: s["parent"] for s in spans}
    has_failing_descendant: set[str] = set()
    for s in spans:
        if not s["error"]:
            continue
        ancestor, seen = s["parent"], set()
        while ancestor and ancestor not in seen:
            seen.add(ancestor)
            has_failing_descendant.add(ancestor)
            ancestor = parent_of.get(ancestor)
    origins = [s for s in spans if s["error"] and s["id"] not in has_failing_descendant]
    services: dict[str, dict[str, int]] = defaultdict(lambda: {"spans": 0, "errors": 0})
    for s in spans:
        services[s["service"]]["spans"] += 1
        services[s["service"]]["errors"] += int(s["error"])
    root = min(spans, key=lambda s: s["start_ns"])
    end = max(s["start_ns"] + s["duration_ms"] * 1e6 for s in spans)
    ordered = sorted(spans, key=lambda s: (not s["error"], s["start_ns"]))[:max_spans]

    def compact(s: dict[str, Any]) -> dict[str, Any]:
        out = {k: s[k] for k in ("service", "name", "duration_ms", "error") if s[k] is not None}
        if s["message"]:
            out["message"] = s["message"]
        if s["flags"]:
            out["flags"] = s["flags"]
        return out

    return {
        "span_count": len(spans),
        "root": f"{root['service']}: {root['name']}",
        "duration_ms": round((end - root["start_ns"]) / 1e6, 2),
        "services": dict(services),
        "error_origins": [compact(s) for s in origins],
        "spans": [compact(s) for s in ordered],
        "truncated": len(spans) > max_spans,
    }


# ---------------------------------------------------------------- query hygiene

NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
TRACE_ID_RE = re.compile(r"^[0-9a-f]{16,32}$")


def require_name(value: str, what: str = "service") -> str:
    if not NAME_RE.match(value):
        raise ValueError(f"invalid {what} name: {value!r}")
    return value


def downsample(points: Sequence[tuple[float, float]], max_points: int) -> list[tuple[float, float]]:
    if len(points) <= max_points:
        return list(points)
    step = len(points) / max_points
    return [points[int(i * step)] for i in range(max_points - 1)] + [points[-1]]
