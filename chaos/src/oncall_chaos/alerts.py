"""Read alert state from Prometheus through the Kubernetes API proxy (no port-forward)."""

import time
from collections.abc import Callable
from typing import Any

from oncall_chaos.catalog import ExpectedAlert
from oncall_chaos.kube import Kubectl

PROMETHEUS_PROXY = (
    "/api/v1/namespaces/observability/services/"
    "monitoring-kube-prometheus-prometheus:9090/proxy/api/v1/alerts"
)
IGNORED = {"Watchdog", "InfoInhibitor"}


def active_alerts(kube: Kubectl) -> list[dict[str, Any]]:
    alerts = kube.raw_get(PROMETHEUS_PROXY)["data"]["alerts"]
    return [a for a in alerts if a["labels"].get("alertname") not in IGNORED]


def matches(alert: dict[str, Any], expected: ExpectedAlert) -> bool:
    labels = alert["labels"]
    return (
        labels.get("alertname") == expected.alertname
        and labels.get("service_name") == expected.service_name
    )


def wait_for_alert(
    kube: Kubectl,
    expected: ExpectedAlert,
    timeout_s: int,
    poll_s: float = 10,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
) -> float | None:
    """Seconds until the expected alert is firing, or None on timeout."""
    start = now()
    while now() - start < timeout_s:
        if any(a["state"] == "firing" and matches(a, expected) for a in active_alerts(kube)):
            return now() - start
        sleep(poll_s)
    return None


def wait_until_clear(
    kube: Kubectl,
    expected: ExpectedAlert,
    timeout_s: int,
    poll_s: float = 10,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
) -> float | None:
    start = now()
    while now() - start < timeout_s:
        if not any(matches(a, expected) for a in active_alerts(kube)):
            return now() - start
        sleep(poll_s)
    return None


def baseline_problems(kube: Kubectl, namespace: str) -> list[str]:
    """Reasons the cluster is not in a clean state to start an experiment."""
    problems: list[str] = []
    for dep in kube.get_json("deployments", "-n", namespace)["items"]:
        want = dep["spec"].get("replicas", 1)
        have = dep["status"].get("availableReplicas", 0)
        if have < want:
            problems.append(f"deployment {dep['metadata']['name']}: {have}/{want} available")
    for a in active_alerts(kube):
        labels = a["labels"]
        problems.append(
            f"alert {labels.get('alertname')} ({labels.get('service_name', '?')}) is {a['state']}"
        )
    return problems
