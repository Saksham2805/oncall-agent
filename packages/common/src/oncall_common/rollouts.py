"""Deployment revisions: what a pod template contains and what changed between two."""

from typing import Any

REVISION = "deployment.kubernetes.io/revision"
RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"


def summarize_template(template: dict[str, Any]) -> dict[str, Any]:
    containers = template.get("spec", {}).get("containers", [])
    return {
        "images": {c["name"]: c["image"] for c in containers},
        "env": {
            f"{c['name']}.{e['name']}": e.get("value")
            for c in containers
            for e in c.get("env", [])
            if "value" in e
        },
        "limits": {c["name"]: c.get("resources", {}).get("limits", {}) for c in containers},
        "restarted_at": template.get("metadata", {}).get("annotations", {}).get(RESTARTED_AT),
    }


def describe_template_change(
    before: dict[str, Any] | None, after: dict[str, Any]
) -> tuple[str, list[str]]:
    """Classify a revision (initial / restart / deploy) and list what changed."""
    if before is None:
        return "initial", []
    changes = []
    for key, label in (("images", "image"), ("env", "env"), ("limits", "limits")):
        old, new = before[key], after[key]
        for k in sorted(set(old) | set(new)):
            if old.get(k) != new.get(k):
                changes.append(f"{label} {k}: {old.get(k)!r} -> {new.get(k)!r}")
    if not changes and before["restarted_at"] != after["restarted_at"]:
        return "restart", ["pods restarted (restartedAt annotation)"]
    return "deploy", changes or ["pod template changed"]
