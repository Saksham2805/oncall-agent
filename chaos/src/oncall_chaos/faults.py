"""Inject and revert faults. Active faults are tracked in a ConfigMap so the injector is
stateless between runs and reverts restore exactly what was changed."""

import json
from datetime import UTC, datetime
from typing import Any

from oncall_chaos.catalog import (
    NAMESPACE,
    BadEnvFault,
    BadLimitsFault,
    ChaosMeshFault,
    Fault,
    FlagFault,
)
from oncall_chaos.kube import Kubectl, KubectlError
from oncall_common.changes import build_change_record, flag_change_description
from oncall_common.flags import FLAGD_CONFIGMAP, FLAGD_FILE, set_flag_variant

STATE_CONFIGMAP = "chaos-state"
FLAG_CONFIGMAP = FLAGD_CONFIGMAP
FLAG_FILE = FLAGD_FILE
FLAGD_LIVE_PATH = "/app/data/demo.flagd.json"


def chaos_resource_name(fault: Fault) -> str:
    return f"chaos-{fault.id.lower()}"


# ---------------------------------------------------------------- state
def read_state(kube: Kubectl) -> dict[str, dict[str, Any]]:
    try:
        data = kube.get_json("configmap", STATE_CONFIGMAP, "-n", NAMESPACE).get("data") or {}
    except KubectlError:
        return {}
    return {fault_id: json.loads(raw) for fault_id, raw in data.items()}


def _write_state(kube: Kubectl, state: dict[str, dict[str, Any]]) -> None:
    kube.apply(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": STATE_CONFIGMAP, "namespace": NAMESPACE},
            "data": {fid: json.dumps(entry) for fid, entry in state.items()},
        }
    )


def _remember(kube: Kubectl, fault: Fault, original: dict[str, Any]) -> None:
    state = read_state(kube)
    state[fault.id] = {"injected_at": datetime.now(UTC).isoformat(), "original": original}
    _write_state(kube, state)


def _forget(kube: Kubectl, fault: Fault) -> None:
    state = read_state(kube)
    state.pop(fault.id, None)
    _write_state(kube, state)


# ---------------------------------------------------------------- flags
# Flag changes are recorded in the change log the way a flag console's audit log would be.
# Deployment faults need no record (Kubernetes keeps ReplicaSet history) and Chaos Mesh
# faults get none on purpose: they model failures nobody changed anything for.
FLAG_CHANGE_ACTOR = "feature-flag-console"


def _record_flag_change(
    kube: Kubectl, flag: str, before: str, after: str, flag_description: str | None
) -> None:
    kube.apply(
        build_change_record(
            NAMESPACE,
            kind="feature_flag",
            service="flagd",
            description=flag_change_description(flag, before, after, flag_description),
            actor=FLAG_CHANGE_ACTOR,
            details={"flag": flag, "from": before, "to": after},
        )
    )


def _apply_flag_document(kube: Kubectl, document: dict[str, Any]) -> None:
    text = json.dumps(document, indent=2)
    kube.apply(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": FLAG_CONFIGMAP, "namespace": NAMESPACE},
            "data": {FLAG_FILE: text},
        }
    )
    # flagd copied the ConfigMap once at pod start and watches the copy, so also update the
    # live file; if that is not possible, restart flagd so it re-reads the ConfigMap.
    # Replace the file in one step: `cat > file` truncates it first, flagd's file watcher then
    # reads an empty file, rejects it, and can miss the event that carries the content, so
    # the change is silently never applied.
    try:
        tmp = f"{FLAGD_LIVE_PATH}.tmp"
        kube.run(
            "exec", "-i", "-n", NAMESPACE, "deploy/flagd", "-c", "flagd-ui", "--",
            "sh", "-c", f"cat > {tmp} && mv {tmp} {FLAGD_LIVE_PATH}",
            stdin=text,
        )  # fmt: skip
    except KubectlError:
        kube.run("rollout", "restart", "deploy/flagd", "-n", NAMESPACE)
        kube.run("rollout", "status", "deploy/flagd", "-n", NAMESPACE, "--timeout=180s")


def _flag_document(kube: Kubectl) -> dict[str, Any]:
    cm = kube.get_json("configmap", FLAG_CONFIGMAP, "-n", NAMESPACE)
    return json.loads(cm["data"][FLAG_FILE])


def _inject_flag(kube: Kubectl, fault: Fault, m: FlagFault) -> dict[str, Any]:
    document = _flag_document(kube)
    previous = set_flag_variant(document, m.flag, m.variant)
    _apply_flag_document(kube, document)
    _record_flag_change(
        kube, m.flag, previous, m.variant, document["flags"][m.flag].get("description")
    )
    return {"flag": m.flag, "variant": previous}


def _revert_flag(kube: Kubectl, m: FlagFault, original: dict[str, Any]) -> None:
    document = _flag_document(kube)
    current = set_flag_variant(document, original["flag"], original["variant"])
    _apply_flag_document(kube, document)
    if current != original["variant"]:
        _record_flag_change(
            kube,
            original["flag"],
            current,
            original["variant"],
            document["flags"][original["flag"]].get("description"),
        )


# ---------------------------------------------------------------- bad deploy
def _container_env(kube: Kubectl, deployment: str) -> dict[str, str]:
    dep = kube.get_json("deployment", deployment, "-n", NAMESPACE)
    env = dep["spec"]["template"]["spec"]["containers"][0].get("env", [])
    return {e["name"]: e.get("value", "") for e in env if "value" in e}


def _set_env(kube: Kubectl, deployment: str, env: dict[str, str]) -> None:
    kube.run("set", "env", f"deployment/{deployment}", "-n", NAMESPACE,
             *[f"{k}={v}" for k, v in env.items()])  # fmt: skip
    kube.run("rollout", "status", f"deployment/{deployment}", "-n", NAMESPACE, "--timeout=180s")


def _inject_bad_env(kube: Kubectl, m: BadEnvFault) -> dict[str, Any]:
    current = _container_env(kube, m.deployment)
    original = {k: current.get(k, "") for k in m.env}
    _set_env(kube, m.deployment, m.env)
    return {"deployment": m.deployment, "env": original}


def _revert_bad_env(kube: Kubectl, m: BadEnvFault, original: dict[str, Any]) -> None:
    current = _container_env(kube, m.deployment)
    # If someone (the agent) already fixed it, current no longer matches the injected values.
    if all(current.get(k) == v for k, v in m.env.items()):
        _set_env(kube, m.deployment, original["env"])


# ---------------------------------------------------------------- bad limits
def _memory_limit(kube: Kubectl, deployment: str) -> str:
    dep = kube.get_json("deployment", deployment, "-n", NAMESPACE)
    container = dep["spec"]["template"]["spec"]["containers"][0]
    return container.get("resources", {}).get("limits", {}).get("memory", "")


def _set_memory_limit(kube: Kubectl, deployment: str, memory: str) -> None:
    kube.run("set", "resources", f"deployment/{deployment}", "-n", NAMESPACE,
             f"--limits=memory={memory}")  # fmt: skip


def _inject_bad_limits(kube: Kubectl, m: BadLimitsFault) -> dict[str, Any]:
    previous = _memory_limit(kube, m.deployment)
    if not previous:
        raise ValueError(f"{m.deployment} has no memory limit to restore afterwards")
    # No rollout wait: the new pod never becomes ready, which is the fault. The old pod keeps
    # serving, as a rolling update would leave it.
    _set_memory_limit(kube, m.deployment, m.memory)
    return {"deployment": m.deployment, "memory": previous}


def _revert_bad_limits(kube: Kubectl, m: BadLimitsFault, original: dict[str, Any]) -> None:
    # If someone (the agent) already rolled it back, the limit no longer matches the fault's.
    if _memory_limit(kube, m.deployment) == m.memory:
        _set_memory_limit(kube, m.deployment, original["memory"])
        kube.run(
            "rollout", "status", f"deployment/{m.deployment}", "-n", NAMESPACE, "--timeout=180s"
        )


# ---------------------------------------------------------------- chaos mesh
def _chaos_manifest(fault: Fault, m: ChaosMeshFault) -> dict[str, Any]:
    manifest = json.loads(json.dumps(m.manifest))
    manifest["metadata"] = {"name": chaos_resource_name(fault), "namespace": NAMESPACE}
    return manifest


# ---------------------------------------------------------------- public API
def inject(kube: Kubectl, fault: Fault) -> None:
    if fault.id in read_state(kube):
        raise RuntimeError(f"{fault.id} is already active; revert it first")
    m = fault.mechanism
    if isinstance(m, FlagFault):
        original = _inject_flag(kube, fault, m)
    elif isinstance(m, BadEnvFault):
        original = _inject_bad_env(kube, m)
    elif isinstance(m, BadLimitsFault):
        original = _inject_bad_limits(kube, m)
    else:
        kube.apply(_chaos_manifest(fault, m))
        original = {}
    _remember(kube, fault, original)


def revert(kube: Kubectl, fault: Fault) -> bool:
    """Undo a fault. Returns False if it was not active."""
    entry = read_state(kube).get(fault.id)
    if entry is None:
        return False
    m = fault.mechanism
    if isinstance(m, FlagFault):
        _revert_flag(kube, m, entry["original"])
    elif isinstance(m, BadEnvFault):
        _revert_bad_env(kube, m, entry["original"])
    elif isinstance(m, BadLimitsFault):
        _revert_bad_limits(kube, m, entry["original"])
    else:
        kube.delete(
            m.manifest["kind"].lower() + ".chaos-mesh.org", chaos_resource_name(fault), NAMESPACE
        )
    _forget(kube, fault)
    return True
