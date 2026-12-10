"""Tools against fake backends: query shapes in, compact results out."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from oncall_common.changes import build_change_record
from oncall_tools import changes, cluster, logs, metrics
from oncall_tools.deps import Deps

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC).timestamp()


class FakeProm:
    def __init__(
        self, scalars: dict[str, float] | None = None, vectors: list | None = None
    ) -> None:
        self.scalars, self.vectors, self.queries = scalars or {}, vectors or [], []

    def scalar(self, expr: str, at: float | None = None) -> float | None:
        self.queries.append(expr)
        for needle, value in self.scalars.items():
            if needle in expr:
                return value
        return None

    def query(self, expr: str, at: float | None = None) -> list:
        self.queries.append(expr)
        return self.vectors

    def query_range(self, expr: str, start: float, end: float, step_s: float) -> list:
        self.queries.append(expr)
        return [
            {
                "metric": {},
                "values": [[NOW - 600 + 30 * i, "0.01" if i < 12 else "0.5"] for i in range(20)],
            }
        ]


class FakeLoki:
    def __init__(self, streams: list) -> None:
        self.streams, self.queries = streams, []

    def query_range(
        self, logql: str, start: float, end: float, limit: int, direction: str = "backward"
    ) -> list:
        self.queries.append(logql)
        return self.streams


class FakeKube:
    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes

    def get(self, path: str, params: dict | None = None) -> Any:
        return self.routes[path]


def deps(**kwargs: Any) -> Deps:
    base: dict[str, Any] = {
        "prom": FakeProm(),
        "loki": FakeLoki([]),
        "tempo": None,
        "kube": FakeKube({}),
        "sessions": None,
    }
    base.update(kwargs)
    return Deps(namespace="otel-demo", now=lambda: NOW, **base)  # pyright: ignore[reportArgumentType]


def test_red_metrics_reports_current_baseline_and_failing_operations() -> None:
    prom = FakeProm(
        scalars={'status_code="STATUS_CODE_ERROR"}[15m]': 0.5, "[15m]": 1.0, "offset": 0.0},
        vectors=[{"metric": {"span_name": "charge"}, "value": [NOW, "0.5"]}],
    )
    out = metrics.get_red_metrics(deps(prom=prom), "payment", 15)
    assert out["current"]["error_ratio"] == 0.5
    assert out["top_failing_operations"] == [{"operation": "charge", "errors_per_s": 0.5}]
    assert all('service_name="payment"' in q for q in prom.queries)


def test_window_limits_are_enforced() -> None:
    with pytest.raises(ValueError, match="minutes"):
        metrics.get_red_metrics(deps(), "payment", 10_000)


def test_change_point_tool_reports_the_shift() -> None:
    out = metrics.detect_change_point(deps(), "payment", "error_ratio", 10)
    assert out["change"]["direction"] == "up"
    assert out["samples"] == 20


def test_query_promql_rejects_empty_or_huge_expressions() -> None:
    for expr in ("", "x" * 1001):
        with pytest.raises(ValueError):
            metrics.query_promql(deps(), expr)


def test_error_signatures_query_and_grouping() -> None:
    stream = {
        "stream": {"detected_level": "warn", "trace_id": "abc"},
        "values": [
            [str(int((NOW - i) * 1e9)), f"Payment request failed. Invalid token. id={i}"]
            for i in range(3)
        ],
    }
    loki = FakeLoki([stream])
    out = logs.top_error_signatures(deps(loki=loki), "payment", 15)
    assert out["problem_lines"] == 3
    assert out["signatures"][0]["count"] == 3
    assert loki.queries[0].startswith('{service_name="payment"} | detected_level=~')


def test_search_logs_escapes_regex_and_quotes() -> None:
    loki = FakeLoki([])
    logs.search_logs(deps(loki=loki), "payment", 'card "4111" (visa)', 15)
    assert (
        loki.queries[0]
        == '{service_name="payment"} |~ "(?i)card\\\\ \\"4111\\"\\\\ \\\\(visa\\\\)"'
    )


def replicaset(
    deployment: str, revision: int, created: str, env: dict[str, str], replicas: int = 0
) -> dict:
    return {
        "metadata": {
            "ownerReferences": [{"kind": "Deployment", "name": deployment}],
            "annotations": {"deployment.kubernetes.io/revision": str(revision)},
            "creationTimestamp": created,
        },
        "status": {"replicas": replicas},
        "spec": {"template": {"spec": {"containers": [
            {"name": deployment, "image": "demo:1", "env": [{"name": k, "value": v} for k, v in env.items()]}
        ]}}},
    }  # fmt: skip


def kube_with_history() -> FakeKube:
    flag_change = build_change_record(
        "otel-demo", "feature_flag", "flagd", "feature flag paymentFailure changed: off -> 50%",
        "feature-flag-console", {"flag": "paymentFailure"},
    )  # fmt: skip
    record = json.loads(flag_change["data"]["record"])
    record["ts"] = "2026-12-10T08:55:00+00:00"
    flag_change["data"]["record"] = json.dumps(record)
    return FakeKube(
        {
            "/apis/apps/v1/namespaces/otel-demo/replicasets": {
                "items": [
                    replicaset(
                        "checkout", 1, "2026-12-09T08:00:00Z", {"PAYMENT_ADDR": "payment:8080"}
                    ),
                    replicaset(
                        "checkout",
                        2,
                        "2026-12-10T08:50:00Z",
                        {"PAYMENT_ADDR": "invalid:0"},
                        replicas=1,
                    ),
                ]
            },
            "/api/v1/namespaces/otel-demo/configmaps": {"items": [flag_change]},
        }
    )


def test_rollout_history_describes_what_changed() -> None:
    out = cluster.get_rollout_history(deps(kube=kube_with_history()), "checkout")
    assert [r["kind"] for r in out["revisions"]] == ["initial", "deploy"]
    assert out["revisions"][1]["changes"] == [
        "env checkout.PAYMENT_ADDR: 'payment:8080' -> 'invalid:0'"
    ]
    assert out["revisions"][1]["active"] is True


def test_recent_changes_merge_rollouts_and_flag_records_newest_first() -> None:
    out = changes.list_recent_changes(deps(kube=kube_with_history()), 60)
    assert [c["kind"] for c in out["changes"]] == ["feature_flag", "deploy"]
    assert "paymentFailure" in out["changes"][0]["description"]
    assert out["changes"][1]["service"] == "checkout"
    # The initial revision (yesterday) is outside the window and never counts as a change.
    assert len(out["changes"]) == 2
