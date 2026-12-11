"""Kubernetes tools (read-only): workload state, warning events, rollout history, resource use."""

import re
from datetime import UTC, datetime
from typing import Any

from oncall_common.rollouts import REVISION, describe_template_change, summarize_template
from oncall_tools.analysis import require_name
from oncall_tools.deps import Deps


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _selector(match_labels: dict[str, str]) -> str:
    return ",".join(f"{k}={v}" for k, v in sorted(match_labels.items()))


def get_workload_status(deps: Deps, name: str) -> dict[str, Any]:
    require_name(name, "deployment")
    ns = deps.namespace
    dep = deps.kube.get(f"/apis/apps/v1/namespaces/{ns}/deployments/{name}")
    spec, status = dep["spec"], dep.get("status", {})
    pods = deps.kube.get(
        f"/api/v1/namespaces/{ns}/pods",
        params={"labelSelector": _selector(spec["selector"]["matchLabels"])},
    )["items"]
    containers = spec["template"]["spec"]["containers"]
    return {
        "deployment": name,
        "revision": dep["metadata"].get("annotations", {}).get(REVISION),
        "replicas": {
            "desired": spec.get("replicas", 1),
            "ready": status.get("readyReplicas", 0),
            "available": status.get("availableReplicas", 0),
            "updated": status.get("updatedReplicas", 0),
        },
        "conditions": [
            {
                "type": c["type"],
                "status": c["status"],
                "reason": c.get("reason"),
                "message": c.get("message", "")[:200],
            }
            for c in status.get("conditions", [])
        ],
        "containers": [
            {
                "name": c["name"],
                "image": c["image"],
                "limits": c.get("resources", {}).get("limits", {}),
            }
            for c in containers
        ],
        "pods": [_pod_summary(p) for p in pods[:10]],
    }


def _pod_summary(pod: dict[str, Any]) -> dict[str, Any]:
    statuses = pod.get("status", {}).get("containerStatuses", [])
    out: dict[str, Any] = {
        "name": pod["metadata"]["name"],
        "phase": pod.get("status", {}).get("phase"),
        "ready": all(s.get("ready") for s in statuses) if statuses else False,
        "restarts": sum(s.get("restartCount", 0) for s in statuses),
    }
    for s in statuses:
        waiting = s.get("state", {}).get("waiting")
        if waiting:
            out["waiting"] = {
                "reason": waiting.get("reason"),
                "message": (waiting.get("message") or "")[:200],
            }
        last = s.get("lastState", {}).get("terminated")
        if last:
            out["last_termination"] = {
                "reason": last.get("reason"),
                "exit_code": last.get("exitCode"),
                "finished_at": last.get("finishedAt"),
            }
    return out


def get_events(
    deps: Deps, minutes: int = 30, name_contains: str | None = None, include_normal: bool = False
) -> dict[str, Any]:
    m = deps.window(minutes)
    cutoff = deps.now() - m * 60
    items = deps.kube.get(f"/api/v1/namespaces/{deps.namespace}/events")["items"]
    events = []
    for e in items:
        last = _ts(
            e.get("lastTimestamp")
            or e.get("eventTime")
            or e.get("metadata", {}).get("creationTimestamp")
        )
        if last is None or last < cutoff:
            continue
        if not include_normal and e.get("type") != "Warning":
            continue
        obj = e.get("involvedObject", {})
        if name_contains and name_contains not in obj.get("name", ""):
            continue
        events.append(
            {
                "last_seen": datetime.fromtimestamp(last, UTC).isoformat(timespec="seconds"),
                "type": e.get("type"),
                "reason": e.get("reason"),
                "object": f"{obj.get('kind')}/{obj.get('name')}",
                "count": e.get("count") or 1,
                "message": (e.get("message") or "")[:250],
            }
        )
    events.sort(key=lambda e: e["last_seen"], reverse=True)
    return {"minutes": m, "events": events[:30], "truncated": len(events) > 30}


# ---------------------------------------------------------------- rollout history


_SCALED_UP_FROM_ZERO = re.compile(r"^Scaled up replica set (\S+) (?:from 0 )?to [1-9]")


def _rollout_times(deps: Deps) -> dict[str, str]:
    """ReplicaSet name -> the last time it went live (scaled up from zero).

    A deployment that returns to an earlier pod template (a rollback, or re-applying an old
    config) reuses that template's ReplicaSet, which keeps its original creation time. Only
    the deployment controller's event says when it went live again; repeats of the same
    event are merged, so its last timestamp is the latest rollout. Events expire (an hour by
    default), after which the creation time is all there is.
    """
    items = deps.kube.get(
        f"/api/v1/namespaces/{deps.namespace}/events",
        params={"fieldSelector": "reason=ScalingReplicaSet"},
    )["items"]
    times: dict[str, str] = {}
    for e in items:
        match = _SCALED_UP_FROM_ZERO.match(e.get("message") or "")
        seen = e.get("lastTimestamp") or e.get("eventTime")
        if not match or not seen:
            continue
        name = match.group(1)
        if name not in times or (_ts(seen) or 0) > (_ts(times[name]) or 0):
            times[name] = seen
    return times


def _revisions(deps: Deps, deployment: str | None = None) -> dict[str, list[dict[str, Any]]]:
    """ReplicaSets grouped by owning deployment, oldest revision first.

    `rolled_out` is when the revision last went live; `created` can be much older when an
    earlier ReplicaSet was reused.
    """
    items = deps.kube.get(f"/apis/apps/v1/namespaces/{deps.namespace}/replicasets")["items"]
    live = _rollout_times(deps)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for rs in items:
        owners = [
            o["name"]
            for o in rs["metadata"].get("ownerReferences", [])
            if o.get("kind") == "Deployment"
        ]
        if not owners or (deployment and owners[0] != deployment):
            continue
        revision = int(rs["metadata"].get("annotations", {}).get(REVISION, "0"))
        created = rs["metadata"]["creationTimestamp"]
        went_live = live.get(rs["metadata"].get("name", ""))
        grouped.setdefault(owners[0], []).append(
            {
                "revision": revision,
                "created": created,
                "rolled_out": went_live
                if went_live and (_ts(went_live) or 0) > (_ts(created) or 0)
                else created,
                "replicas": rs.get("status", {}).get("replicas", 0),
                "facts": summarize_template(rs["spec"]["template"]),
                "change_cause": rs["metadata"]
                .get("annotations", {})
                .get("kubernetes.io/change-cause"),
            }
        )
    for revisions in grouped.values():
        revisions.sort(key=lambda r: r["revision"])
    return grouped


def get_rollout_history(deps: Deps, deployment: str) -> dict[str, Any]:
    require_name(deployment, "deployment")
    revisions = _revisions(deps, deployment).get(deployment, [])
    history, previous = [], None
    for r in revisions:
        kind, changes = describe_template_change(previous, r["facts"])
        history.append(
            {
                "revision": r["revision"],
                "rolled_out": r["rolled_out"],
                "active": r["replicas"] > 0,
                "kind": kind,
                "changes": changes,
                "change_cause": r["change_cause"],
            }
        )
        previous = r["facts"]
    return {"deployment": deployment, "revisions": history[-10:]}


def get_resource_usage(deps: Deps, name: str, minutes: int = 30) -> dict[str, Any]:
    require_name(name, "container")
    m = deps.window(minutes)
    sel = f'namespace="{deps.namespace}",container="{name}"'
    mem_now = deps.prom.scalar(f"max(container_memory_working_set_bytes{{{sel}}})")
    mem_peak = deps.prom.scalar(
        f"max(max_over_time(container_memory_working_set_bytes{{{sel}}}[{m}m]))"
    )
    cpu_now = deps.prom.scalar(f"sum(rate(container_cpu_usage_seconds_total{{{sel}}}[5m]))")
    mem_limit = deps.prom.scalar(
        f'max(kube_pod_container_resource_limits{{{sel},resource="memory"}})'
    )
    cpu_limit = deps.prom.scalar(f'max(kube_pod_container_resource_limits{{{sel},resource="cpu"}})')

    def pct(value: float | None, limit: float | None) -> float | None:
        return round(100 * value / limit, 1) if value is not None and limit else None

    return {
        "container": name,
        "memory_mib": {
            "now": round(mem_now / 2**20, 1) if mem_now is not None else None,
            "peak": round(mem_peak / 2**20, 1) if mem_peak is not None else None,
            "limit": round(mem_limit / 2**20, 1) if mem_limit else None,
            "now_pct_of_limit": pct(mem_now, mem_limit),
        },
        "cpu_cores": {
            "now": round(cpu_now, 3) if cpu_now is not None else None,
            "limit": cpu_limit,
            "now_pct_of_limit": pct(cpu_now, cpu_limit),
        },
    }
