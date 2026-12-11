"""What changed recently: deployment revisions (from ReplicaSets) plus change-log records
for things Kubernetes does not track itself, such as feature flags."""

from datetime import datetime
from typing import Any

from oncall_common.changes import CHANGE_LABEL, parse_change_record
from oncall_common.rollouts import describe_template_change
from oncall_tools.cluster import _revisions
from oncall_tools.deps import Deps


def _epoch(iso_ts: str) -> float:
    return datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).timestamp()


def list_recent_changes(
    deps: Deps, minutes: int = 60, service: str | None = None
) -> dict[str, Any]:
    m = deps.window(minutes)
    cutoff = deps.now() - m * 60
    changes: list[dict[str, Any]] = []

    for deployment, revisions in _revisions(deps).items():
        previous = None
        for r in revisions:
            kind, details = describe_template_change(previous, r["facts"])
            previous = r["facts"]
            if kind == "initial" or _epoch(r["rolled_out"]) < cutoff:
                continue
            changes.append(
                {
                    "ts": r["rolled_out"],
                    "kind": kind,
                    "service": deployment,
                    "description": f"{deployment} revision {r['revision']}: " + "; ".join(details),
                    "actor": r["change_cause"] or "unknown",
                }
            )

    records = deps.kube.get(
        f"/api/v1/namespaces/{deps.namespace}/configmaps",
        params={"labelSelector": f"{CHANGE_LABEL}=true"},
    )["items"]
    for cm in records:
        record = parse_change_record(cm)
        if record is None or _epoch(record["ts"]) < cutoff:
            continue
        changes.append(
            {k: record.get(k) for k in ("ts", "kind", "service", "description", "actor")}
        )

    if service:
        changes = [c for c in changes if c["service"] == service]
    changes.sort(key=lambda c: c["ts"], reverse=True)
    return {"minutes": m, "changes": changes[:30], "truncated": len(changes) > 30}
