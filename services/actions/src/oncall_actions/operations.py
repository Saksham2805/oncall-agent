"""Write operations. Each one first computes a plan from live state; with dry_run it returns
only the plan. Executing requires an approval token for exactly this call, checked here as
well as at the gateway, so the actions server is safe even if reached directly."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from oncall_common.approvals import ApprovalError, verify_approval
from oncall_common.changes import build_change_record, flag_change_description
from oncall_common.flags import FLAGD_CONFIGMAP, FLAGD_FILE, set_flag_variant
from oncall_common.kube import KubeClient
from oncall_common.rollouts import (
    RESTARTED_AT,
    REVISION,
    describe_template_change,
    summarize_template,
)

MAX_REPLICAS = 5
ACTOR = "oncall-agent"


class ActionError(ValueError):
    pass


class FlagStore(Protocol):
    def write(self, document: dict[str, Any]) -> None: ...


class FlagConsole:
    """Writes the live flag file through flagd-ui's API. flagd reloads a written file at
    once and tells its clients which flags changed. Restarting flagd instead is not enough:
    some clients reconnect and keep serving the value they had cached.

    Write-only on purpose: flagd-ui's read returns its own in-memory copy, which goes stale
    whenever anything else writes the file."""

    def __init__(self, base_url: str, client: httpx.Client | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._http = client or httpx.Client(timeout=10.0)

    def write(self, document: dict[str, Any]) -> None:
        try:
            self._http.post(f"{self._base}/write", json={"data": document}).raise_for_status()
        except httpx.HTTPError as exc:
            raise ActionError(f"could not write live feature flags: {exc}") from exc


@dataclass
class ActionDeps:
    kube: KubeClient
    namespace: str
    approval_secret: str | None
    flags: FlagStore
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))


def _authorize(deps: ActionDeps, tool: str, arguments: dict[str, Any], token: str | None) -> str:
    """Return the approver, or raise. Fails closed when no secret is configured."""
    if not deps.approval_secret:
        raise ActionError("writes are disabled: no approval key configured")
    if not token:
        raise ActionError("approval_token is required when dry_run is false")
    try:
        claims = verify_approval(deps.approval_secret, token, tool, arguments)
    except ApprovalError as exc:
        raise ActionError(str(exc)) from exc
    return str(claims.get("sub", "unknown"))


def _deployment_path(deps: ActionDeps, name: str) -> str:
    return f"/apis/apps/v1/namespaces/{deps.namespace}/deployments/{name}"


def _replicasets(deps: ActionDeps, deployment: str) -> list[dict[str, Any]]:
    items = deps.kube.get(f"/apis/apps/v1/namespaces/{deps.namespace}/replicasets")["items"]

    def owned_by_deployment(rs: dict[str, Any]) -> bool:
        owners = rs["metadata"].get("ownerReferences", [])
        return any(o.get("kind") == "Deployment" and o["name"] == deployment for o in owners)

    owned = [rs for rs in items if owned_by_deployment(rs)]
    return sorted(
        owned, key=lambda rs: int(rs["metadata"].get("annotations", {}).get(REVISION, "0"))
    )


# ---------------------------------------------------------------- rollback


def rollback_deployment(
    deps: ActionDeps,
    deployment: str,
    to_revision: int | None,
    dry_run: bool,
    approval_token: str | None,
) -> dict[str, Any]:
    requested = {"deployment": deployment, "to_revision": to_revision}  # as approved
    dep = deps.kube.get(_deployment_path(deps, deployment))
    current_rev = int(dep["metadata"].get("annotations", {}).get(REVISION, "0"))
    revisions = {
        int(rs["metadata"]["annotations"][REVISION]): rs for rs in _replicasets(deps, deployment)
    }
    if to_revision is None:
        older = [r for r in revisions if r < current_rev]
        if not older:
            raise ActionError(f"{deployment} has no earlier revision to roll back to")
        to_revision = max(older)
    if to_revision not in revisions or to_revision == current_rev:
        raise ActionError(
            f"revision {to_revision} is not a valid rollback target (current {current_rev})"
        )
    target = revisions[to_revision]["spec"]["template"]
    _, diff = describe_template_change(
        summarize_template(dep["spec"]["template"]), summarize_template(target)
    )
    plan = {
        "deployment": deployment,
        "from_revision": current_rev,
        "to_revision": to_revision,
        "changes": diff,
    }
    if dry_run:
        return {"dry_run": True, "plan": plan}

    approver = _authorize(deps, "rollback_deployment", requested, approval_token)
    template = json.loads(json.dumps(target))
    template.get("metadata", {}).get("labels", {}).pop("pod-template-hash", None)
    dep["spec"]["template"] = template
    dep["metadata"].setdefault("annotations", {})["kubernetes.io/change-cause"] = (
        f"rollback to revision {to_revision} by {ACTOR}, approved by {approver}"
    )
    deps.kube.put(
        _deployment_path(deps, deployment), dep
    )  # resourceVersion guards concurrent edits
    return {"dry_run": False, "applied": True, "plan": plan, "approved_by": approver}


# ---------------------------------------------------------------- restart


def restart_deployment(
    deps: ActionDeps, deployment: str, dry_run: bool, approval_token: str | None
) -> dict[str, Any]:
    dep = deps.kube.get(_deployment_path(deps, deployment))
    plan = {
        "deployment": deployment,
        "replicas": dep["spec"].get("replicas", 1),
        "effect": "rolling restart of all pods",
    }
    if dry_run:
        return {"dry_run": True, "plan": plan}
    approver = _authorize(deps, "restart_deployment", {"deployment": deployment}, approval_token)
    deps.kube.patch(
        _deployment_path(deps, deployment),
        {
            "spec": {
                "template": {"metadata": {"annotations": {RESTARTED_AT: deps.now().isoformat()}}}
            }
        },
    )
    return {"dry_run": False, "applied": True, "plan": plan, "approved_by": approver}


# ---------------------------------------------------------------- scale


def scale_deployment(
    deps: ActionDeps, deployment: str, replicas: int, dry_run: bool, approval_token: str | None
) -> dict[str, Any]:
    if not 1 <= replicas <= MAX_REPLICAS:
        raise ActionError(f"replicas must be between 1 and {MAX_REPLICAS}")
    scale = deps.kube.get(_deployment_path(deps, deployment) + "/scale")
    plan = {
        "deployment": deployment,
        "from_replicas": scale["spec"].get("replicas", 0),
        "to_replicas": replicas,
    }
    if dry_run:
        return {"dry_run": True, "plan": plan}
    approver = _authorize(
        deps, "scale_deployment", {"deployment": deployment, "replicas": replicas}, approval_token
    )
    deps.kube.patch(
        _deployment_path(deps, deployment) + "/scale",
        {"spec": {"replicas": replicas}},
        strategic=False,
    )
    return {"dry_run": False, "applied": True, "plan": plan, "approved_by": approver}


# ---------------------------------------------------------------- feature flags


def set_feature_flag(
    deps: ActionDeps, flag: str, variant: str, dry_run: bool, approval_token: str | None
) -> dict[str, Any]:
    # The ConfigMap is the record of the current flags: every writer (this action and the
    # chaos tool) updates it together with the live file flagd serves.
    path = f"/api/v1/namespaces/{deps.namespace}/configmaps/{FLAGD_CONFIGMAP}"
    configmap = deps.kube.get(path)
    document = json.loads(configmap["data"][FLAGD_FILE])
    try:
        previous = set_flag_variant(document, flag, variant)
    except (KeyError, ValueError) as exc:
        raise ActionError(str(exc).strip("'\"")) from exc
    plan = {
        "flag": flag,
        "from": previous,
        "to": variant,
        "effect": "flagd reloads the flag live and notifies its clients",
    }
    if dry_run or previous == variant:
        return {
            "dry_run": dry_run,
            "plan": plan,
            **({"note": "already set"} if previous == variant else {}),
        }

    approver = _authorize(
        deps, "set_feature_flag", {"flag": flag, "variant": variant}, approval_token
    )
    deps.flags.write(document)
    configmap["data"][FLAGD_FILE] = json.dumps(document, indent=2)
    deps.kube.put(path, configmap)  # resourceVersion guards concurrent edits
    deps.kube.post(
        f"/api/v1/namespaces/{deps.namespace}/configmaps",
        build_change_record(
            deps.namespace,
            kind="feature_flag",
            service="flagd",
            description=flag_change_description(
                flag, previous, variant, document["flags"][flag].get("description")
            ),
            actor=f"{ACTOR} (approved by {approver})",
            details={"flag": flag, "from": previous, "to": variant},
        ),
    )
    return {"dry_run": False, "applied": True, "plan": plan, "approved_by": approver}
