"""Metrics tools over Prometheus. RED metrics come from the span metrics the demo's
collector derives from server spans."""

from typing import Any

from oncall_tools.analysis import downsample, find_change_point, iso, require_name
from oncall_tools.deps import Deps

CALLS = "traces_span_metrics_calls_total"
BUCKETS = "traces_span_metrics_duration_milliseconds_bucket"
SIGNALS = ("error_ratio", "p95_latency_ms", "request_rate")
MAX_SERIES = 10
MAX_POINTS = 30


def _selector(service: str, errors: bool = False) -> str:
    status = ',status_code="STATUS_CODE_ERROR"' if errors else ""
    return f'{{service_name="{service}",span_kind="SPAN_KIND_SERVER"{status}}}'


def _red(deps: Deps, service: str, rng: str, offset: str = "") -> dict[str, float | None]:
    rate = deps.prom.scalar(f"sum(rate({CALLS}{_selector(service)}[{rng}]{offset}))")
    errors = deps.prom.scalar(f"sum(rate({CALLS}{_selector(service, True)}[{rng}]{offset}))")
    buckets = f"rate({BUCKETS}{_selector(service)}[{rng}]{offset})"
    p95 = deps.prom.scalar(f"histogram_quantile(0.95, sum by (le) ({buckets}))")
    ratio = (errors or 0.0) / rate if rate else None
    return {
        "request_rate_per_s": _round(rate),
        "error_ratio": _round(ratio),
        "p95_latency_ms": _round(p95),
    }


def _round(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def get_red_metrics(deps: Deps, service: str, window_minutes: int = 15) -> dict[str, Any]:
    require_name(service)
    w = deps.window(window_minutes)
    current = _red(deps, service, f"{w}m")
    baseline = _red(deps, service, "60m", f" offset {w}m")
    failing = deps.prom.query(
        f"topk(5, sum by (span_name) (rate({CALLS}{_selector(service, True)}[{w}m])))"
    )
    return {
        "service": service,
        "window_minutes": w,
        "current": current,
        "baseline_previous_hour": baseline,
        "top_failing_operations": [
            {
                "operation": r["metric"].get("span_name", "?"),
                "errors_per_s": round(float(r["value"][1]), 4),
            }
            for r in failing
            if float(r["value"][1]) > 0
        ],
        "note": None
        if current["request_rate_per_s"]
        else "no server spans for this service in the window",
    }


def _signal_expr(service: str, signal: str) -> str:
    if signal == "request_rate":
        return f"sum(rate({CALLS}{_selector(service)}[2m]))"
    if signal == "error_ratio":
        return (
            f"(sum(rate({CALLS}{_selector(service, True)}[2m])) or vector(0))"
            f" / sum(rate({CALLS}{_selector(service)}[2m]))"
        )
    if signal == "p95_latency_ms":
        return f"histogram_quantile(0.95, sum by (le) (rate({BUCKETS}{_selector(service)}[2m])))"
    raise ValueError(f"signal must be one of {', '.join(SIGNALS)}")


def detect_change_point(
    deps: Deps, service: str, signal: str = "error_ratio", minutes: int = 60
) -> dict[str, Any]:
    require_name(service)
    m = deps.window(minutes)
    end = deps.now()
    series = deps.prom.query_range(_signal_expr(service, signal), end - m * 60, end, step_s=30)
    points = [(float(t), float(v)) for t, v in series[0]["values"]] if series else []
    points = [(t, v) for t, v in points if v == v]  # drop NaN
    change = find_change_point(points)
    return {
        "service": service,
        "signal": signal,
        "minutes": m,
        "samples": len(points),
        "latest": round(points[-1][1], 6) if points else None,
        "change": change,
        "note": None if change else "no clear shift in this window",
    }


def query_promql(
    deps: Deps, expr: str, minutes: int = 30, step_seconds: int = 60
) -> dict[str, Any]:
    if not expr.strip() or len(expr) > 1000:
        raise ValueError("expr must be 1-1000 characters")
    m = deps.window(minutes)
    step = max(15, step_seconds)
    end = deps.now()
    series = deps.prom.query_range(expr, end - m * 60, end, step_s=step)
    out = []
    for s in series[:MAX_SERIES]:
        points = [(float(t), float(v)) for t, v in s["values"]]
        values = [v for _, v in points if v == v]
        out.append(
            {
                "labels": s["metric"],
                "last": round(values[-1], 6) if values else None,
                "min": round(min(values), 6) if values else None,
                "max": round(max(values), 6) if values else None,
                "points": [[iso(t), round(v, 6)] for t, v in downsample(points, MAX_POINTS)],
            }
        )
    return {"series": out, "series_total": len(series), "truncated": len(series) > MAX_SERIES}
