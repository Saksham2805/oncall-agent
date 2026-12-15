import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from oncall_chaos import alerts, faults, target
from oncall_chaos.catalog import Catalog, ExpectedAlert, load_catalog
from oncall_chaos.kube import Kubectl, KubectlError
from oncall_chaos.target import Target, TargetError, resolve_target

FLAG_DOC = {
    "flags": {
        "paymentFailure": {"defaultVariant": "off", "variants": {"off": 0, "50%": 0.5}},
        "cartFailure": {"defaultVariant": "off", "variants": {"off": 0, "50%": 0.5}},
    }
}


class FakeCluster:
    """In-memory stand-in for kubectl covering the verbs the injector uses."""

    def __init__(self, exec_fails: bool = False) -> None:
        self.configmaps: dict[str, dict] = {
            "flagd-config": {"data": {"demo.flagd.json": json.dumps(FLAG_DOC)}}
        }
        self.calls: list[list[str]] = []
        self.exec_fails = exec_fails
        self.deployment_env = {"PAYMENT_ADDR": "payment:8080"}
        self.memory_limit = "100Mi"
        self.applied: list[dict] = []

    def __call__(self, argv: Sequence[str], stdin: str | None) -> str:
        args = list(argv)[5:]  # drop: kubectl --kubeconfig X --context Y
        self.calls.append(args)
        verb = args[0]
        if verb == "get" and args[1] == "configmap":
            name = args[2]
            if name not in self.configmaps:
                raise KubectlError("not found")
            return json.dumps(self.configmaps[name])
        if verb == "get" and args[1] == "deployment":
            env = [{"name": k, "value": v} for k, v in self.deployment_env.items()]
            limits = {"memory": self.memory_limit} if self.memory_limit else {}
            container = {"env": env, "resources": {"limits": limits}}
            return json.dumps({"spec": {"template": {"spec": {"containers": [container]}}}})
        if verb == "apply":
            manifest = json.loads(stdin or "{}")
            self.applied.append(manifest)
            if manifest["kind"] == "ConfigMap":
                self.configmaps[manifest["metadata"]["name"]] = {"data": manifest["data"]}
            return ""
        if verb == "exec" and self.exec_fails:
            raise KubectlError("no shell")
        if verb == "set" and args[1] == "resources":
            self.memory_limit = next(a for a in args if a.startswith("--limits=")).split("=", 2)[2]
        if verb == "set" and args[1] == "env":
            for pair in (a for a in args[3:] if "=" in a):
                key, value = pair.split("=", 1)
                self.deployment_env[key] = value
        return ""


@pytest.fixture
def cluster() -> FakeCluster:
    return FakeCluster()


def make_kube(cluster: FakeCluster) -> Kubectl:
    return Kubectl(Target(Path("kubeconfig-for-tests"), "kind-test"), runner=cluster)


def current_flag(cluster: FakeCluster, flag: str) -> str:
    doc = json.loads(cluster.configmaps["flagd-config"]["data"]["demo.flagd.json"])
    return doc["flags"][flag]["defaultVariant"]


# ------------------------------------------------------------------ catalog
def test_catalog_loads_and_ids_are_unique() -> None:
    catalog = load_catalog()
    assert isinstance(catalog, Catalog)
    assert {"F01", "F02", "F03", "F04", "F10", "F13"} <= {f.id for f in catalog.faults}


def test_every_fault_declares_ground_truth_and_expected_alert() -> None:
    for fault in load_catalog().faults:
        assert fault.truth.root_cause_service
        assert fault.truth.category
        assert fault.expect_alert.service_name
        assert not set(fault.truth.acceptable_actions) & set(fault.truth.forbidden_actions)


def test_catalog_lookup_is_case_insensitive_and_rejects_unknown() -> None:
    catalog = load_catalog()
    assert catalog.get("f01").id == "F01"
    with pytest.raises(KeyError, match="unknown fault"):
        catalog.get("F99")


PERCENTS = {"off", "10%", "25%", "50%", "75%", "90%", "100%"}
# The demo's flagd flags the catalog uses, with the variants flagd defines for each.
FLAGD_VARIANTS = {
    "adHighCpu": {"off", "on"},
    "cartFailure": PERCENTS,
    "emailMemoryLeak": {"off", "1x", "10x", "100x", "1000x", "10000x"},
    "intlShippingSlowdown": {"off", "5sec", "10sec"},
    "kafkaQueueProblems": {"off", "on"},
    "loadGeneratorFloodHomepage": {"off", "on"},
    "paymentFailure": PERCENTS,
    "paymentUnreachable": {"off", "on"},
    "productCatalogFailure": {"off", "on"},
    "productCatalogLockContention": {"off", "on"},
}


def test_flag_faults_reference_real_flags_and_variants() -> None:
    # Guards typos: every flag fault must name a flag/variant pair flagd defines.
    for fault in load_catalog().faults:
        if fault.mechanism.kind == "flag":
            assert fault.mechanism.flag in FLAGD_VARIANTS, fault.id
            assert fault.mechanism.variant in FLAGD_VARIANTS[fault.mechanism.flag], fault.id


# ------------------------------------------------------------------ target guard
def test_non_local_target_requires_matching_confirmation(tmp_path: Path) -> None:
    cfg = tmp_path / "kubeconfig"
    cfg.write_text("x")
    env = {"ONCALL_KUBECONFIG": str(cfg), "ONCALL_KUBE_CONTEXT": "gke_prod"}
    with pytest.raises(TargetError, match="ONCALL_CONFIRM_CONTEXT"):
        resolve_target(env)
    with pytest.raises(TargetError, match="ONCALL_CONFIRM_CONTEXT"):
        resolve_target({**env, "ONCALL_CONFIRM_CONTEXT": "other"})
    assert resolve_target({**env, "ONCALL_CONFIRM_CONTEXT": "gke_prod"}) == Target(cfg, "gke_prod")


def test_partial_target_configuration_is_rejected() -> None:
    with pytest.raises(TargetError, match="together"):
        resolve_target({"ONCALL_KUBE_CONTEXT": "x"})


def test_default_target_never_falls_back_to_user_kubeconfig(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Independent of whether this host happens to have a local cluster already: point
    # LOCAL_KUBECONFIG at a path that provably does not exist.
    monkeypatch.setattr(target, "LOCAL_KUBECONFIG", tmp_path / "no-such-kubeconfig.yaml")
    with pytest.raises(TargetError, match="cluster-up"):
        resolve_target({})


def test_default_target_resolves_to_the_local_kubeconfig_when_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    local_kubeconfig = tmp_path / "kubeconfig.yaml"
    local_kubeconfig.write_text("x")
    monkeypatch.setattr(target, "LOCAL_KUBECONFIG", local_kubeconfig)
    assert resolve_target({}) == Target(local_kubeconfig, "kind-oncall")
    assert resolve_target({"ONCALL_KIND_CLUSTER": "other"}) == Target(
        local_kubeconfig, "kind-other"
    )


# ------------------------------------------------------------------ injection
def test_inject_flag_updates_configmap_and_live_file_then_reverts(cluster: FakeCluster) -> None:
    kube = make_kube(cluster)
    fault = load_catalog().get("F01")

    faults.inject(kube, fault)

    assert current_flag(cluster, "paymentFailure") == "50%"
    assert any(c[0] == "exec" for c in cluster.calls)
    assert "F01" in faults.read_state(kube)

    assert faults.revert(kube, fault) is True
    assert current_flag(cluster, "paymentFailure") == "off"
    assert faults.read_state(kube) == {}


def test_the_live_flag_file_is_replaced_atomically_never_truncated(cluster: FakeCluster) -> None:
    # `cat > file` empties the file first; flagd's watcher reads that, rejects it, and can miss
    # the event with the content, so a flag change is silently never applied.
    faults.inject(make_kube(cluster), load_catalog().get("F01"))
    command = next(c for c in cluster.calls if c[0] == "exec")[-1]
    live = faults.FLAGD_LIVE_PATH
    assert command == f"cat > {live}.tmp && mv {live}.tmp {live}"


def test_flag_injection_restarts_flagd_when_live_update_is_impossible() -> None:
    cluster = FakeCluster(exec_fails=True)
    faults.inject(make_kube(cluster), load_catalog().get("F03"))
    assert ["rollout", "restart", "deploy/flagd", "-n", "otel-demo"] in cluster.calls


def bad_limits_fault():
    from oncall_chaos.catalog import BadLimitsFault, ExpectedAlert, Fault, GroundTruth

    return Fault(
        id="FX", title="email OOM", mechanism=BadLimitsFault(deployment="email", memory="16Mi"),
        expect_alert=ExpectedAlert(alertname="ContainerOOMKilled", service_name="email"),
        truth=GroundTruth(root_cause_service="email", category="bad_deploy"),
    )  # fmt: skip


def test_bad_limits_sets_a_low_memory_limit_without_waiting_and_restores_it(
    cluster: FakeCluster,
) -> None:
    kube, fault = make_kube(cluster), bad_limits_fault()
    faults.inject(kube, fault)
    assert cluster.memory_limit == "16Mi"
    assert not any(
        c[:2] == ["rollout", "status"] for c in cluster.calls
    )  # the pod never gets ready
    assert faults.read_state(kube)["FX"]["original"] == {"deployment": "email", "memory": "100Mi"}

    faults.revert(kube, fault)
    assert cluster.memory_limit == "100Mi"


def test_bad_limits_revert_leaves_an_already_fixed_limit_alone(cluster: FakeCluster) -> None:
    kube, fault = make_kube(cluster), bad_limits_fault()
    faults.inject(kube, fault)
    cluster.memory_limit = "128Mi"  # someone rolled it back to something else meanwhile
    faults.revert(kube, fault)
    assert cluster.memory_limit == "128Mi"


def test_bad_limits_needs_an_existing_limit_to_restore(cluster: FakeCluster) -> None:
    cluster.memory_limit = ""
    with pytest.raises(ValueError, match="no memory limit"):
        faults.inject(make_kube(cluster), bad_limits_fault())


def test_inject_twice_is_refused(cluster: FakeCluster) -> None:
    kube = make_kube(cluster)
    fault = load_catalog().get("F01")
    faults.inject(kube, fault)
    with pytest.raises(RuntimeError, match="already active"):
        faults.inject(kube, fault)


def test_revert_of_inactive_fault_is_a_noop(cluster: FakeCluster) -> None:
    assert faults.revert(make_kube(cluster), load_catalog().get("F01")) is False


def test_set_flag_variant_rejects_unknown_flag_and_variant() -> None:
    doc = json.loads(json.dumps(FLAG_DOC))
    with pytest.raises(KeyError):
        faults.set_flag_variant(doc, "nope", "on")
    with pytest.raises(ValueError, match="not valid"):
        faults.set_flag_variant(doc, "paymentFailure", "75%")


def test_bad_env_restores_original_value(cluster: FakeCluster) -> None:
    kube = make_kube(cluster)
    fault = load_catalog().get("F10")
    faults.inject(kube, fault)
    assert cluster.deployment_env["PAYMENT_ADDR"] == "invalid-host:0"
    faults.revert(kube, fault)
    assert cluster.deployment_env["PAYMENT_ADDR"] == "payment:8080"


def test_bad_env_revert_leaves_an_already_remediated_deployment_alone(cluster: FakeCluster) -> None:
    kube = make_kube(cluster)
    fault = load_catalog().get("F10")
    faults.inject(kube, fault)
    cluster.deployment_env["PAYMENT_ADDR"] = "payment:8080"  # the agent rolled it back
    cluster.calls.clear()
    faults.revert(kube, fault)
    assert not any(c[:2] == ["set", "env"] for c in cluster.calls)


def test_chaos_mesh_fault_applies_named_resource_and_deletes_it(cluster: FakeCluster) -> None:
    kube = make_kube(cluster)
    fault = load_catalog().get("F13")
    faults.inject(kube, fault)
    chaos = next(m for m in cluster.applied if m["kind"] == "Schedule")
    assert chaos["metadata"] == {"name": "chaos-f13", "namespace": "otel-demo"}
    faults.revert(kube, fault)
    assert [
        "delete",
        "schedule.chaos-mesh.org",
        "chaos-f13",
        "-n",
        "otel-demo",
        "--ignore-not-found",
    ] in cluster.calls


# ------------------------------------------------------------------ alerts
class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def alert(name: str, service: str, state: str) -> dict:
    return {"labels": {"alertname": name, "service_name": service}, "state": state}


def test_wait_for_alert_returns_elapsed_time_once_firing(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    expected = ExpectedAlert(alertname="ServiceErrorRateHigh", service_name="payment")
    polls = iter([[], [alert("ServiceErrorRateHigh", "payment", "pending")],
                  [alert("ServiceErrorRateHigh", "payment", "firing")]])  # fmt: skip
    monkeypatch.setattr(alerts, "active_alerts", lambda _kube: next(polls))
    elapsed = alerts.wait_for_alert(None, expected, 300, sleep=clock.sleep, now=clock.now)  # pyright: ignore[reportArgumentType]
    assert elapsed == 20


def test_wait_for_alert_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    expected = ExpectedAlert(alertname="ServiceErrorRateHigh", service_name="payment")
    monkeypatch.setattr(alerts, "active_alerts", lambda _kube: [alert("Other", "cart", "firing")])
    assert alerts.wait_for_alert(None, expected, 60, sleep=clock.sleep, now=clock.now) is None  # pyright: ignore[reportArgumentType]


def test_wait_until_clear_ignores_other_services(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    expected = ExpectedAlert(alertname="ServiceErrorRateHigh", service_name="payment")
    monkeypatch.setattr(
        alerts, "active_alerts", lambda _kube: [alert("ServiceErrorRateHigh", "cart", "firing")]
    )
    assert alerts.wait_until_clear(None, expected, 60, sleep=clock.sleep, now=clock.now) == 0  # pyright: ignore[reportArgumentType]
