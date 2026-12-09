"""chaos - inject and revert catalogued faults on the target system."""

import argparse
import sys
from collections.abc import Sequence

from oncall_chaos import alerts, faults
from oncall_chaos.catalog import NAMESPACE, Fault, load_catalog
from oncall_chaos.kube import Kubectl, KubectlError
from oncall_chaos.target import TargetError, resolve_target


def _cmd_list(_: argparse.Namespace, __: Kubectl | None) -> int:
    for f in load_catalog().faults:
        cause = f.truth.root_cause_service
        print(f"{f.id:<5} {f.mechanism.kind:<11} {f.title}  [root cause: {cause}]")
    return 0


def _cmd_inject(args: argparse.Namespace, kube: Kubectl) -> int:
    fault = load_catalog().get(args.fault)
    problems = alerts.baseline_problems(kube, NAMESPACE)
    if problems and not args.force:
        print("cluster is not at baseline (use --force to inject anyway):", file=sys.stderr)
        print("\n".join(f"  - {p}" for p in problems), file=sys.stderr)
        return 2
    faults.inject(kube, fault)
    print(f"injected {fault.id}: {fault.title}")
    if args.wait_alert:
        exp = fault.expect_alert
        print(f"waiting up to {args.timeout}s for {exp.alertname}/{exp.service_name} ...")
        elapsed = alerts.wait_for_alert(kube, exp, args.timeout)
        if elapsed is None:
            print("alert did NOT fire in time", file=sys.stderr)
            return 1
        print(f"alert firing after {elapsed:.0f}s")
    return 0


def _cmd_revert(args: argparse.Namespace, kube: Kubectl) -> int:
    catalog = load_catalog()
    targets: list[Fault] = (
        [catalog.get(fid) for fid in faults.read_state(kube)]
        if args.all
        else [catalog.get(args.fault)]
    )
    code = 0
    for fault in targets:
        print(
            f"reverted {fault.id}" if faults.revert(kube, fault) else f"{fault.id} was not active"
        )
        if args.wait_clear:
            elapsed = alerts.wait_until_clear(kube, fault.expect_alert, args.timeout)
            if elapsed is None:
                print(f"alert for {fault.id} did NOT clear in time", file=sys.stderr)
                code = 1
            else:
                print(f"alert cleared after {elapsed:.0f}s")
    return code


def _cmd_status(_: argparse.Namespace, kube: Kubectl) -> int:
    state = faults.read_state(kube)
    print("active faults:", ", ".join(state) if state else "none")
    firing = alerts.active_alerts(kube)
    for a in firing:
        labels = a["labels"]
        service = labels.get("service_name", "?")
        print(f"  alert {labels.get('alertname')} service={service} {a['state']}")
    return 0


def _cmd_baseline(_: argparse.Namespace, kube: Kubectl) -> int:
    problems = alerts.baseline_problems(kube, NAMESPACE)
    if problems:
        print("\n".join(problems))
        return 1
    print("baseline ok")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chaos", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list catalogued faults")
    p = sub.add_parser("inject", help="inject a fault")
    p.add_argument("fault")
    p.add_argument("--wait-alert", action="store_true", help="wait for the expected alert to fire")
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--force", action="store_true", help="skip the baseline check")
    p = sub.add_parser("revert", help="revert a fault")
    p.add_argument("fault", nargs="?")
    p.add_argument("--all", action="store_true")
    p.add_argument("--wait-clear", action="store_true", help="wait for the alert to clear")
    p.add_argument("--timeout", type=int, default=300)
    sub.add_parser("status", help="show active faults and firing alerts")
    sub.add_parser("baseline-check", help="verify the cluster is healthy before an experiment")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "revert" and not (args.all or args.fault):
        print("revert needs a fault id or --all", file=sys.stderr)
        return 2
    handlers = {
        "list": _cmd_list,
        "inject": _cmd_inject,
        "revert": _cmd_revert,
        "status": _cmd_status,
        "baseline-check": _cmd_baseline,
    }
    try:
        kube = None if args.command == "list" else Kubectl(resolve_target())
        return handlers[args.command](args, kube)  # pyright: ignore[reportArgumentType]
    except (TargetError, KubectlError, KeyError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
