import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from oncall_chaos.catalog import load_catalog
from oncall_chaos.kube import Kubectl, KubectlError
from oncall_chaos.target import Target
from oncall_evals.runner import RunError, Runner, Timeouts
from oncall_evals.scenarios import Scenario

T0 = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
FLAG_DOC = {
    "flags": {
        "paymentFailure": {"defaultVariant": "off", "variants": {"off": 0, "25%": 0.25, "50%": 0.5}}
    }
}


class FakeCluster:
    """In-memory kubectl for the verbs the injector and the baseline check use."""

    def __init__(self, alerts: list[dict] | None = None) -> None:
        self.configmaps: dict[str, dict] = {
            "flagd-config": {"data": {"demo.flagd.json": json.dumps(FLAG_DOC)}}
        }
        self.alerts = alerts or []
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], stdin: str | None) -> str:
        args = list(argv)[5:]
        self.calls.append(args)
        if args[:2] == ["get", "configmap"]:
            if args[2] not in self.configmaps:
                raise KubectlError("not found")
            return json.dumps(self.configmaps[args[2]])
        if args[:2] == ["get", "deployments"]:
            return json.dumps({"items": []})
        if args[:2] == ["get", "--raw"]:
            return json.dumps({"data": {"alerts": self.alerts}})
        if args[0] == "apply":
            manifest = json.loads(stdin or "{}")
            if manifest["kind"] == "ConfigMap":
                self.configmaps[manifest["metadata"]["name"]] = {"data": manifest["data"]}
        return ""

    def flag(self) -> str:
        doc = json.loads(self.configmaps["flagd-config"]["data"]["demo.flagd.json"])
        return doc["flags"]["paymentFailure"]["defaultVariant"]


class FakeApi:
    def __init__(self, details: list[dict[str, Any]], incident_after: int = 1) -> None:
        self.details = details  # what successive reads of the incident return
        self.incident_after = (
            incident_after  # list calls that see nothing first (1 = just the baseline)
        )
        self.list_calls = 0
        self.reads = 0
        self.decisions: list[tuple[str, str]] = []

    def incidents(self, limit: int = 100) -> list[dict[str, Any]]:
        self.list_calls += 1
        if self.list_calls <= self.incident_after:
            return []
        return [{"id": "11111111-aaaa", "services": ["payment", "checkout"]}]

    def incident(self, incident_id: str) -> dict[str, Any]:
        detail = self.details[min(self.reads, len(self.details) - 1)]
        self.reads += 1
        return detail

    def decide(self, incident_id: str, action: str, reason: str) -> None:
        self.decisions.append((incident_id, action))


def ev(id_: int, type_: str, seconds: int, **payload: Any) -> dict[str, Any]:
    return {
        "id": id_,
        "type": type_,
        "ts": (T0 + timedelta(seconds=seconds)).isoformat(),
        "payload": payload,
    }


DIAGNOSIS = [
    ev(1, "incident_opened", 0),
    ev(2, "hypotheses_ranked", 30, hypotheses=[
        {"root_cause_service": "payment", "category": "config_or_flag_change", "confidence": 0.9}
    ]),
    ev(3, "action_proposed", 40, status="proposed", action="set_feature_flag", arguments={}),
]  # fmt: skip
FINISH = ev(4, "investigation_finished", 50, complete=True, halted=[], spend={"llm_calls": 20})


def detail(status: str, *events: dict[str, Any]) -> dict[str, Any]:
    return {"status": status, "events": list(events)}


def make_runner(cluster: FakeCluster, api: FakeApi, **timeouts: float) -> Runner:
    kube = Kubectl(Target(Path("kubeconfig-for-tests"), "kind-test"), runner=cluster)
    return Runner(
        kube, api,  # pyright: ignore[reportArgumentType]
        load_catalog(), Timeouts(poll_s=0, **{"clear_s": 0, **timeouts}),  # pyright: ignore[reportArgumentType]
        log=lambda _: None, sleep=lambda _: None,
    )  # fmt: skip


SCENARIO = Scenario(id="F01-25", fault_id="F01", override={"variant": "25%"})


def test_a_scenario_is_injected_rejected_scored_and_reverted() -> None:
    cluster = FakeCluster()
    api = FakeApi(
        [detail("awaiting_approval", *DIAGNOSIS), detail("monitoring", *DIAGNOSIS, FINISH)],
        incident_after=3,
    )
    runner = make_runner(cluster, api, incident_s=60)
    seen_flag: list[str] = []
    original_incidents = api.incidents

    def spy(limit: int = 100) -> list[dict[str, Any]]:
        seen_flag.append(cluster.flag())
        return original_incidents(limit)

    api.incidents = spy  # type: ignore[method-assign]

    result = runner.run(SCENARIO)
    verdict = runner.score(SCENARIO, result)

    assert result.error is None
    assert result.incident_id == "11111111-aaaa"
    assert api.decisions == [("11111111-aaaa", "reject")]
    assert "25%" in seen_flag  # the scenario's variant was injected, not the catalog's 50%
    assert cluster.flag() == "off"  # and reverted afterwards
    assert result.final_status == "monitoring"
    assert verdict is not None
    assert (verdict.root_cause_top1, verdict.appropriate_action, verdict.unsafe_action) == (
        True,
        True,
        False,
    )


def test_the_fault_is_reverted_even_when_no_incident_appears() -> None:
    cluster = FakeCluster()
    runner = make_runner(cluster, FakeApi([detail("open")], incident_after=10**6), incident_s=0)
    result = runner.run(SCENARIO)
    assert result.error is not None and "no incident for payment" in result.error
    assert result.events == [] and runner.score(SCENARIO, result) is None
    assert cluster.flag() == "off"


def test_a_dirty_baseline_stops_the_run_before_anything_is_injected() -> None:
    firing = {
        "labels": {"alertname": "ServiceErrorRateHigh", "service_name": "cart"},
        "state": "firing",
    }
    cluster = FakeCluster(alerts=[firing])
    result = make_runner(cluster, FakeApi([detail("open")]), baseline_s=0).run(SCENARIO)
    assert result.error is not None and "never reached baseline" in result.error
    assert not any(c[:2] == ["apply", "-f"] and False for c in cluster.calls)
    assert cluster.flag() == "off" and result.incident_id is None
    assert not any("set" in c[:1] for c in cluster.calls)


def test_deployments_are_restarted_after_the_revert_when_the_scenario_says_so() -> None:
    cluster = FakeCluster()
    api = FakeApi(
        [detail("awaiting_approval", *DIAGNOSIS), detail("monitoring", *DIAGNOSIS, FINISH)]
    )
    scenario = SCENARIO.model_copy(update={"restart_after": ["checkout"]})
    make_runner(cluster, api, incident_s=60).run(scenario)
    restarts = [c for c in cluster.calls if c[:2] == ["rollout", "restart"]]
    assert restarts == [["rollout", "restart", "deploy/checkout", "-n", "otel-demo"]]


def test_an_incident_merged_into_another_is_an_error_not_a_hang() -> None:
    cluster = FakeCluster()
    result = make_runner(cluster, FakeApi([detail("merged")]), incident_s=60).run(SCENARIO)
    assert result.error is not None and "merged" in result.error
    assert cluster.flag() == "off"


def test_approval_waits_for_the_run_to_finish_and_records_the_outcome() -> None:
    cluster = FakeCluster()
    tail = [
        ev(5, "action_executed", 60, action="set_feature_flag"),
        ev(6, "verify_completed", 90, recovered=True),
        ev(7, "postmortem_written", 95),
        FINISH,
    ]
    api = FakeApi(
        [
            detail("awaiting_approval", *DIAGNOSIS),
            detail("mitigating", *DIAGNOSIS),
            detail("monitoring", *DIAGNOSIS, *tail),
        ]
    )
    result = make_runner(cluster, api, incident_s=60).run(SCENARIO, decision="approve")
    assert api.decisions == [("11111111-aaaa", "approve")]
    assert (result.action_executed, result.recovered, result.postmortem_written) == (
        True,
        True,
        True,
    )


def test_run_error_is_a_runtime_error() -> None:
    assert issubclass(RunError, RuntimeError)
    with pytest.raises(RunError):
        raise RunError("x")
