import json
from datetime import UTC, datetime
from typing import Any

import pytest

from oncall_actions import operations as ops
from oncall_common.approvals import mint_approval

SECRET = "test-approval-key-0123456789abcdef"
DEP = "/apis/apps/v1/namespaces/otel-demo/deployments/checkout"


def rs(revision: int, addr: str) -> dict:
    return {
        "metadata": {
            "ownerReferences": [{"kind": "Deployment", "name": "checkout"}],
            "annotations": {"deployment.kubernetes.io/revision": str(revision)},
        },
        "spec": {"template": {
            "metadata": {"labels": {"app": "checkout", "pod-template-hash": f"h{revision}"}},
            "spec": {"containers": [{"name": "checkout", "image": "demo:1",
                                     "env": [{"name": "PAYMENT_ADDR", "value": addr}]}]},
        }},
    }  # fmt: skip


class FakeKube:
    def __init__(self) -> None:
        self.flags = {
            "flags": {
                "paymentFailure": {"defaultVariant": "50%", "variants": {"off": 0, "50%": 0.5}}
            }
        }
        self.writes: list[tuple[str, str, Any]] = []

    def get(self, path: str, params: dict | None = None) -> Any:
        if path == DEP:
            return {
                "metadata": {
                    "annotations": {"deployment.kubernetes.io/revision": "2"},
                    "resourceVersion": "7",
                },
                "spec": {"replicas": 1, "template": rs(2, "invalid:0")["spec"]["template"]},
            }
        if path == DEP + "/scale":
            return {"spec": {"replicas": 1}}
        if path.endswith("/replicasets"):
            return {"items": [rs(1, "payment:8080"), rs(2, "invalid:0")]}
        if path.endswith("/configmaps/flagd-config"):
            return {
                "metadata": {"resourceVersion": "3"},
                "data": {"demo.flagd.json": json.dumps(self.flags)},
            }
        raise AssertionError(f"unexpected GET {path}")

    def put(self, path: str, body: dict) -> Any:
        self.writes.append(("PUT", path, body))
        return body

    def patch(self, path: str, body: dict, strategic: bool = True) -> Any:
        self.writes.append(("PATCH", path, body))
        return body

    def post(self, path: str, body: dict) -> Any:
        self.writes.append(("POST", path, body))
        return body


class FakeFlags:
    def __init__(self) -> None:
        self.writes: list[dict] = []

    def write(self, document: dict) -> None:
        self.writes.append(json.loads(json.dumps(document)))


@pytest.fixture
def kube() -> FakeKube:
    return FakeKube()


def deps(
    kube: FakeKube, secret: str | None = SECRET, flags: FakeFlags | None = None
) -> ops.ActionDeps:
    return ops.ActionDeps(
        kube=kube,  # pyright: ignore[reportArgumentType]
        namespace="otel-demo",
        approval_secret=secret,
        flags=flags or FakeFlags(),
        now=lambda: datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
    )


def test_rollback_dry_run_shows_the_plan_and_writes_nothing(kube: FakeKube) -> None:
    out = ops.rollback_deployment(deps(kube), "checkout", None, dry_run=True, approval_token=None)
    assert out["plan"] == {
        "deployment": "checkout",
        "from_revision": 2,
        "to_revision": 1,
        "changes": ["env checkout.PAYMENT_ADDR: 'invalid:0' -> 'payment:8080'"],
    }
    assert kube.writes == []


def test_rollback_with_approval_restores_the_previous_template(kube: FakeKube) -> None:
    token = mint_approval(
        SECRET, "rollback_deployment", {"deployment": "checkout"}, approved_by="alice"
    )
    out = ops.rollback_deployment(deps(kube), "checkout", None, dry_run=False, approval_token=token)
    assert out["applied"] is True
    assert out["approved_by"] == "alice"
    method, path, body = kube.writes[0]
    assert (method, path) == ("PUT", DEP)
    container = body["spec"]["template"]["spec"]["containers"][0]
    assert container["env"] == [{"name": "PAYMENT_ADDR", "value": "payment:8080"}]
    assert "pod-template-hash" not in body["spec"]["template"]["metadata"]["labels"]
    assert body["metadata"]["resourceVersion"] == "7"  # optimistic concurrency kept


@pytest.mark.parametrize(
    ("token_args", "message"),
    [
        (None, "approval_token is required"),
        ({"deployment": "payment"}, "does not match"),  # approved a different call
    ],
)
def test_writes_need_a_matching_approval(
    kube: FakeKube, token_args: dict | None, message: str
) -> None:
    token = (
        mint_approval(SECRET, "restart_deployment", token_args, approved_by="a")
        if token_args
        else None
    )
    with pytest.raises(ops.ActionError, match=message):
        ops.restart_deployment(deps(kube), "checkout", dry_run=False, approval_token=token)
    assert kube.writes == []


def test_writes_fail_closed_without_an_approval_key(kube: FakeKube) -> None:
    token = mint_approval(SECRET, "restart_deployment", {"deployment": "checkout"}, approved_by="a")
    with pytest.raises(ops.ActionError, match="disabled"):
        ops.restart_deployment(
            deps(kube, secret=None), "checkout", dry_run=False, approval_token=token
        )


def test_scale_is_bounded(kube: FakeKube) -> None:
    with pytest.raises(ops.ActionError, match="between 1 and 5"):
        ops.scale_deployment(deps(kube), "checkout", 50, dry_run=True, approval_token=None)


def test_feature_flag_change_goes_live_without_restarting_flagd(kube: FakeKube) -> None:
    flags = FakeFlags()
    args = {"flag": "paymentFailure", "variant": "off"}
    token = mint_approval(SECRET, "set_feature_flag", args, approved_by="alice")
    out = ops.set_feature_flag(
        deps(kube, flags=flags), "paymentFailure", "off", dry_run=False, approval_token=token
    )
    assert out["plan"]["from"] == "50%"
    # Written live (flagd reloads and notifies clients), and persisted; flagd not restarted.
    assert [d["flags"]["paymentFailure"]["defaultVariant"] for d in flags.writes] == ["off"]
    kinds = [(m, p.rsplit("/", 1)[-1]) for m, p, _ in kube.writes]
    assert kinds == [("PUT", "flagd-config"), ("POST", "configmaps")]
    saved = json.loads(kube.writes[0][2]["data"]["demo.flagd.json"])
    assert saved["flags"]["paymentFailure"]["defaultVariant"] == "off"
    record = json.loads(kube.writes[1][2]["data"]["record"])
    assert "approved by alice" in record["actor"]


def test_feature_flag_writes_the_whole_configmap_document_live(kube: FakeKube) -> None:
    # flagd-ui's own read can be stale (another writer changed the file), so the document
    # written live comes from the ConfigMap, with only this flag changed.
    kube.flags["flags"]["paymentUnreachable"] = {
        "defaultVariant": "on", "variants": {"on": True, "off": False}
    }  # fmt: skip
    flags = FakeFlags()
    token = mint_approval(
        SECRET, "set_feature_flag", {"flag": "paymentFailure", "variant": "off"}, approved_by="a"
    )
    ops.set_feature_flag(
        deps(kube, flags=flags), "paymentFailure", "off", dry_run=False, approval_token=token
    )
    written = {k: v["defaultVariant"] for k, v in flags.writes[0]["flags"].items()}
    assert written == {"paymentFailure": "off", "paymentUnreachable": "on"}


def test_flag_console_failure_changes_nothing(kube: FakeKube) -> None:
    class Down(FakeFlags):
        def write(self, document: dict) -> None:
            raise ops.ActionError("could not write live feature flags: connection refused")

    token = mint_approval(
        SECRET, "set_feature_flag", {"flag": "paymentFailure", "variant": "off"}, approved_by="a"
    )
    with pytest.raises(ops.ActionError, match="could not write"):
        ops.set_feature_flag(
            deps(kube, flags=Down()), "paymentFailure", "off", dry_run=False, approval_token=token
        )
    assert kube.writes == []


def test_unknown_flag_or_variant_is_rejected(kube: FakeKube) -> None:
    with pytest.raises(ops.ActionError, match="not in flagd config"):
        ops.set_feature_flag(deps(kube), "nope", "off", dry_run=True, approval_token=None)
    with pytest.raises(ops.ActionError, match="not valid"):
        ops.set_feature_flag(deps(kube), "paymentFailure", "75%", dry_run=True, approval_token=None)
