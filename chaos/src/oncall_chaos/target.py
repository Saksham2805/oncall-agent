"""Cluster target resolution. Mirrors deploy/scripts/lib.sh so the injector can never
reach a cluster the deployment scripts would refuse.

Default: the local kind cluster with its dedicated kubeconfig. Anything else needs
ONCALL_KUBECONFIG, ONCALL_KUBE_CONTEXT and ONCALL_CONFIRM_CONTEXT (equal to the context).
The user's default ~/.kube/config is never read implicitly.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCAL_KUBECONFIG = REPO_ROOT / "deploy" / "local" / "kubeconfig.yaml"


class TargetError(RuntimeError):
    pass


@dataclass(frozen=True)
class Target:
    kubeconfig: Path
    context: str


def resolve_target(env: Mapping[str, str] | None = None) -> Target:
    env = os.environ if env is None else env
    kubeconfig = env.get("ONCALL_KUBECONFIG")
    context = env.get("ONCALL_KUBE_CONTEXT")
    if kubeconfig or context:
        if not (kubeconfig and context):
            raise TargetError("set ONCALL_KUBECONFIG together with ONCALL_KUBE_CONTEXT")
        if env.get("ONCALL_CONFIRM_CONTEXT") != context:
            raise TargetError(
                f"refusing non-local target; set ONCALL_CONFIRM_CONTEXT={context} to confirm"
            )
        path = Path(kubeconfig)
        if not path.is_file():
            raise TargetError(f"kubeconfig not found: {path}")
        return Target(path, context)

    cluster = env.get("ONCALL_KIND_CLUSTER", "oncall")
    if not LOCAL_KUBECONFIG.is_file():
        raise TargetError("local cluster not created yet; run: deploy/deploy.sh cluster-up")
    return Target(LOCAL_KUBECONFIG, f"kind-{cluster}")
