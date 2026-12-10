import base64
from typing import Any

import pytest

from oncall_tools.analysis import (
    LogEntry,
    build_template,
    downsample,
    find_change_point,
    group_templates,
    require_name,
    summarize_trace,
)


def test_change_point_finds_the_step_and_its_direction() -> None:
    points = [(1_000 + 30 * i, 0.01) for i in range(20)] + [
        (1_600 + 30 * i, 0.5) for i in range(10)
    ]
    change = find_change_point(points)
    assert change is not None
    assert change["changed_at"].endswith("00:26:40+00:00")  # first point after the step (t=1600)
    assert change["direction"] == "up"
    assert change["before_mean"] == pytest.approx(0.01)
    assert change["after_mean"] == pytest.approx(0.5)
    assert change["score"] > 0.9


def test_change_point_returns_none_for_flat_or_short_series() -> None:
    assert find_change_point([(i, 1.0) for i in range(20)]) is None
    assert find_change_point([(0, 1.0), (1, 5.0)]) is None


def test_log_templates_mask_variables_and_group_repeats() -> None:
    a = build_template(
        "Charge failed for order 8f1c2a3b-0000-4000-8000-123456789abc after 35ms from 10.0.0.7"
    )
    b = build_template(
        "Charge failed for order 11111111-2222-4333-8444-555555555555 after 1200ms from 10.0.0.9"
    )
    assert a == b == "Charge failed for order <uuid> after <num> from <ip>"


def test_group_templates_counts_and_keeps_trace_samples() -> None:
    entries = [
        LogEntry(
            ts=100 + i,
            line=f"Payment request failed. Invalid token. attempt {i}",
            level="warn",
            trace_id=f"t{i}",
        )
        for i in range(5)
    ] + [LogEntry(ts=50, line="cache miss", level="error")]
    groups = group_templates(entries)
    assert groups[0]["count"] == 5
    assert groups[0]["levels"] == ["warn"]
    assert groups[0]["trace_ids"] == ["t0", "t1", "t2"]  # at most three samples
    assert groups[1]["template"] == "cache miss"


def b64(hex_id: str) -> str:
    return base64.b64encode(bytes.fromhex(hex_id)).decode()


def span(
    sid: str, parent: str | None, name: str, error: bool = False, message: str | None = None
) -> dict:
    out: dict[str, Any] = {
        "spanId": b64(sid),
        "name": name,
        "startTimeUnixNano": "1000000000",
        "endTimeUnixNano": "1005000000",
    }
    if parent:
        out["parentSpanId"] = b64(parent)
    if error:
        out["status"] = {"code": "STATUS_CODE_ERROR", **({"message": message} if message else {})}
    return out


def resource(service: str, *spans: dict) -> dict:
    return {
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"spans": list(spans)}],
    }


def test_trace_summary_points_at_the_deepest_failing_span() -> None:
    trace = {
        "resourceSpans": [
            resource("frontend", span("aa" * 8, None, "POST /checkout", error=True)),
            resource(
                "checkout",
                span("bb" * 8, "aa" * 8, "PlaceOrder", error=True, message="failed to charge card"),
            ),
            resource(
                "payment", span("cc" * 8, "bb" * 8, "charge", error=True, message="Invalid token")
            ),
            resource("cart", span("dd" * 8, "bb" * 8, "GetCart")),
        ]
    }
    summary = summarize_trace(trace)
    assert summary["span_count"] == 4
    assert summary["error_origins"] == [
        {
            "service": "payment",
            "name": "charge",
            "duration_ms": 5.0,
            "error": True,
            "message": "Invalid token",
        }
    ]
    assert summary["services"]["checkout"] == {"spans": 1, "errors": 1}
    assert summary["root"] == "frontend: POST /checkout"


def test_name_validation_blocks_query_injection() -> None:
    assert require_name("product-catalog") == "product-catalog"
    for bad in ['payment"} or {x="', "Payment", "", "a" * 64, "-x"]:
        with pytest.raises(ValueError, match="invalid"):
            require_name(bad)


def test_downsample_keeps_the_last_point() -> None:
    points = [(i, float(i)) for i in range(100)]
    out = downsample(points, 10)
    assert len(out) == 10
    assert out[-1] == (99, 99.0)


def test_origin_ignores_failed_ancestors_even_across_a_non_failing_span() -> None:
    # load-generator POST fails (client got a 422) but the proxy's server span is not an
    # error; the real origin is still the payment span further down.
    trace = {
        "resourceSpans": [
            resource("load-generator", span("aa" * 8, None, "POST", error=True)),
            resource("frontend-proxy", span("bb" * 8, "aa" * 8, "ingress")),
            resource("frontend", span("cc" * 8, "bb" * 8, "PlaceOrder", error=True)),
            resource(
                "payment", span("dd" * 8, "cc" * 8, "charge", error=True, message="Invalid token")
            ),
        ]
    }
    origins = summarize_trace(trace)["error_origins"]
    assert [(o["service"], o["name"]) for o in origins] == [("payment", "charge")]
