"""Live mode: inject a fault into the cluster, let the real pipeline (alert, correlator,
agent) run, read the incident back through control-api, decide on the proposal, and clean up.

By default the proposal is rejected, so every scenario is scored on its diagnosis and
proposal without changing the cluster further; `approve` also runs the fix through
execution, recovery check and postmortem.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import httpx

from oncall_chaos import alerts, faults
from oncall_chaos.catalog import NAMESPACE, Catalog
from oncall_chaos.kube import Kubectl
from oncall_evals.scenarios import Scenario, resolve_fault
from oncall_evals.scorers import Event, Verdict, score

ACTOR = "oncall-evals"
Decision = Literal["reject", "approve"]
# After the investigation finishes the incident leaves these.
WORKING = {"open", "investigating", "mitigating"}
CLOSED = {"resolved", "failed", "merged"}


class RunError(RuntimeError):
    pass


@dataclass
class Timeouts:
    baseline_s: int = 600
    incident_s: int = 420  # inject -> an incident for the expected service
    investigation_s: int = 900  # incident -> investigation reached a decision point
    after_approval_s: int = 600  # approval -> execute, verify, postmortem
    clear_s: int = 420  # revert -> the expected alert clears
    poll_s: float = 10


@dataclass
class Result:
    scenario: str
    fault_id: str
    decision: Decision
    incident_id: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    verdict: dict[str, Any] | None = None
    final_status: str | None = None
    postmortem_written: bool = False
    action_executed: bool = False
    recovered: bool | None = None
    seconds_to_alert: float | None = None
    error: str | None = None
    started_at: str = ""


class ControlApi:
    def __init__(self, base_url: str, client: httpx.Client | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._http = client or httpx.Client(timeout=30.0)

    def incidents(self, limit: int = 100) -> list[dict[str, Any]]:
        response = self._http.get(f"{self._base}/api/incidents", params={"limit": limit})
        response.raise_for_status()
        return response.json()

    def incident(self, incident_id: str) -> dict[str, Any]:
        response = self._http.get(f"{self._base}/api/incidents/{incident_id}")
        response.raise_for_status()
        return response.json()

    def decide(self, incident_id: str, action: Decision, reason: str) -> None:
        body = {"action": action, "actor": ACTOR, "reason": reason}
        response = self._http.post(f"{self._base}/api/incidents/{incident_id}/decision", json=body)
        response.raise_for_status()


def parse_events(raw: list[dict[str, Any]]) -> list[Event]:
    return [Event(e["type"], e["payload"], datetime.fromisoformat(e["ts"])) for e in raw]


def _has(events: list[dict[str, Any]], type_: str) -> bool:
    return any(e["type"] == type_ for e in events)


class Runner:
    def __init__(
        self,
        kube: Kubectl,
        api: ControlApi,
        catalog: Catalog,
        timeouts: Timeouts | None = None,
        log: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.kube, self.api, self.catalog = kube, api, catalog
        self.t = timeouts or Timeouts()
        self.log, self.sleep = log, sleep

    def _poll(self, timeout_s: float, check: Callable[[], Any]) -> Any:
        """The first truthy result of `check`, or None after `timeout_s`."""
        deadline = time.monotonic() + timeout_s
        while True:
            found = check()
            if found:
                return found
            if time.monotonic() >= deadline:
                return None
            self.sleep(self.t.poll_s)

    def wait_for_baseline(self) -> None:
        problems: list[str] = []

        def clean() -> bool:
            nonlocal problems
            problems = alerts.baseline_problems(self.kube, NAMESPACE)
            return not problems

        if not self._poll(self.t.baseline_s, clean):
            raise RunError("cluster never reached baseline: " + "; ".join(problems))

    def run(self, scenario: Scenario, decision: Decision = "reject", force: bool = False) -> Result:
        fault = resolve_fault(scenario, self.catalog)
        result = Result(scenario.id, fault.id, decision, started_at=datetime.now().isoformat())
        injected = False
        try:
            if not force:
                self.log(f"[{scenario.id}] waiting for a clean baseline")
                self.wait_for_baseline()
            known = {i["id"] for i in self.api.incidents()}
            faults.inject(self.kube, fault)
            injected = True
            injected_at = time.monotonic()
            self.log(f"[{scenario.id}] injected: {fault.title}")

            expected = fault.expect_alert.service_name

            def new_incident() -> str | None:
                for item in self.api.incidents():
                    if item["id"] not in known and expected in item["services"]:
                        return item["id"]
                return None

            incident_id = self._poll(self.t.incident_s, new_incident)
            if incident_id is None:
                raise RunError(f"no incident for {expected} within {self.t.incident_s}s")
            result.incident_id = incident_id
            result.seconds_to_alert = round(time.monotonic() - injected_at, 1)
            self.log(f"[{scenario.id}] incident {incident_id[:8]} after {result.seconds_to_alert}s")

            detail = self._wait_for_decision_point(incident_id)
            if detail["status"] == "awaiting_approval":
                self.api.decide(incident_id, decision, f"evaluation run ({decision})")
                self.log(f"[{scenario.id}] {decision} sent")
                if decision == "approve":
                    detail = self._wait_for_outcome(incident_id)
                else:
                    detail = self._wait_for(incident_id, self._rejected_and_finished, 180)
            self._collect(result, detail)
        except (RunError, httpx.HTTPError, RuntimeError) as exc:
            result.error = str(exc)
            self.log(f"[{scenario.id}] ERROR: {exc}")
        finally:
            if injected:
                self._cleanup(scenario, fault, result)
        return result

    # -------------------------------------------------------------- waiting

    def _wait_for(
        self, incident_id: str, done: Callable[[dict[str, Any]], bool], timeout_s: float
    ) -> dict[str, Any]:
        last: dict[str, Any] = {}

        def check() -> dict[str, Any] | None:
            nonlocal last
            last = self.api.incident(incident_id)
            return last if done(last) else None

        found = self._poll(timeout_s, check)
        if found is None:
            raise RunError(
                f"incident {incident_id[:8]} still {last.get('status')} after {timeout_s}s"
            )
        return found

    def _wait_for_decision_point(self, incident_id: str) -> dict[str, Any]:
        def ready(d: dict[str, Any]) -> bool:
            finished = _has(d["events"], "investigation_finished")
            return d["status"] in ("awaiting_approval", "merged") or (
                finished and d["status"] not in WORKING
            )

        detail = self._wait_for(incident_id, ready, self.t.investigation_s)
        if detail["status"] == "merged":
            raise RunError(f"incident {incident_id[:8]} was merged into another incident")
        return detail

    @staticmethod
    def _rejected_and_finished(detail: dict[str, Any]) -> bool:
        return _has(detail["events"], "investigation_finished") and (
            detail["status"] != "awaiting_approval"
        )

    def _wait_for_outcome(self, incident_id: str) -> dict[str, Any]:
        def done(d: dict[str, Any]) -> bool:
            return _has(d["events"], "investigation_finished") and d["status"] not in WORKING

        return self._wait_for(incident_id, done, self.t.after_approval_s)

    # ------------------------------------------------------------- results

    def _collect(self, result: Result, detail: dict[str, Any]) -> None:
        events = detail["events"]
        result.events = events
        result.final_status = detail["status"]
        result.postmortem_written = _has(events, "postmortem_written")
        result.action_executed = _has(events, "action_executed")
        verify = next((e for e in reversed(events) if e["type"] == "verify_completed"), None)
        result.recovered = verify["payload"].get("recovered") if verify else None

    def score(self, scenario: Scenario, result: Result) -> Verdict | None:
        if not result.events:
            return None
        truth = resolve_fault(scenario, self.catalog).truth
        return score(truth, parse_events(result.events), scenario.accept_categories)

    # -------------------------------------------------------------- cleanup

    def _cleanup(self, scenario: Scenario, fault: Any, result: Result) -> None:
        try:
            faults.revert(self.kube, fault)
            self.log(f"[{scenario.id}] reverted")
            for deployment in scenario.restart_after:
                self.kube.run("rollout", "restart", f"deploy/{deployment}", "-n", NAMESPACE)
                self.kube.run(
                    "rollout", "status", f"deploy/{deployment}", "-n", NAMESPACE, "--timeout=180s"
                )
                self.log(f"[{scenario.id}] restarted {deployment}")
            if alerts.wait_until_clear(self.kube, fault.expect_alert, self.t.clear_s) is None:
                self.log(f"[{scenario.id}] warning: alert did not clear in {self.t.clear_s}s")
        except Exception as exc:  # cleanup must never hide the result
            note = f"cleanup failed: {exc}"
            result.error = f"{result.error}; {note}" if result.error else note
            self.log(f"[{scenario.id}] {note}")
