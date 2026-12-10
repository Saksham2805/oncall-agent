"""Trace tools over Tempo, and the live service graph Tempo writes into Prometheus."""

from typing import Any

from sqlalchemy import select

from oncall_common.db.catalog import neighbours
from oncall_common.db.models import ServiceCatalogEntry
from oncall_tools.analysis import TRACE_ID_RE, iso, require_name, summarize_trace
from oncall_tools.deps import Deps


def find_error_traces(
    deps: Deps, service: str, minutes: int = 15, limit: int = 10
) -> dict[str, Any]:
    require_name(service)
    m = deps.window(minutes)
    end = deps.now()
    query = f'{{ resource.service.name = "{service}" && status = error }}'
    traces = deps.tempo.search(query, end - m * 60, end, limit=max(1, min(limit, 20)))
    return {
        "service": service,
        "traces": [
            {
                "trace_id": t.get("traceID"),
                "root": f"{t.get('rootServiceName')}: {t.get('rootTraceName')}",
                "start": iso(int(t.get("startTimeUnixNano", 0)) / 1e9),
                "duration_ms": t.get("durationMs"),
                "services_with_errors": sorted(
                    name
                    for name, stats in (t.get("serviceStats") or {}).items()
                    if stats.get("errorCount")
                ),
            }
            for t in traces
        ],
    }


def get_trace_summary(deps: Deps, trace_id: str) -> dict[str, Any]:
    trace_id = trace_id.lower()
    if not TRACE_ID_RE.match(trace_id):
        raise ValueError("trace_id must be 16-32 hex characters")
    return {"trace_id": trace_id, **summarize_trace(deps.tempo.trace(trace_id))}


def get_service_dependencies(deps: Deps, service: str, minutes: int = 15) -> dict[str, Any]:
    require_name(service)
    m = deps.window(minutes)

    def edges(selector: str, peer: str) -> list[dict[str, Any]]:
        total = deps.prom.query(
            f"sum by ({peer}) (rate(traces_service_graph_request_total{{{selector}}}[{m}m]))"
        )
        failed_expr = (
            f"sum by ({peer}) (rate(traces_service_graph_request_failed_total{{{selector}}}[{m}m]))"
        )
        failed = {r["metric"].get(peer): float(r["value"][1]) for r in deps.prom.query(failed_expr)}
        out = []
        for r in total:
            name = r["metric"].get(peer, "?")
            rate = float(r["value"][1])
            out.append(
                {
                    "service": name,
                    "requests_per_s": round(rate, 4),
                    "failure_ratio": round(failed.get(name, 0.0) / rate, 4) if rate else None,
                }
            )
        return sorted(out, key=lambda e: e["requests_per_s"], reverse=True)

    callers = edges(f'server="{service}"', "client")
    callees = edges(f'client="{service}"', "server")
    if callers or callees:
        return {
            "service": service,
            "source": "live service graph",
            "callers": callers,
            "callees": callees,
        }

    # No live traffic data yet: fall back to the static catalog.
    if deps.sessions is None:
        return {"service": service, "source": "none", "callers": [], "callees": []}
    with deps.sessions() as session:
        graph = {
            n: list(d)
            for n, d in session.execute(
                select(ServiceCatalogEntry.name, ServiceCatalogEntry.dependencies)
            )
        }
    return {
        "service": service,
        "source": "static catalog (no live traffic in window)",
        "callers": sorted(n for n in neighbours(graph, service) if service in graph.get(n, [])),
        "callees": sorted(graph.get(service, [])),
    }
