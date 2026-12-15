"""oncall-evals - run fault scenarios against the live cluster and report the results."""

import argparse
import dataclasses
import json
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from oncall_chaos.catalog import load_catalog
from oncall_chaos.kube import Kubectl, KubectlError
from oncall_chaos.target import TargetError, resolve_target
from oncall_evals import report
from oncall_evals.runner import ControlApi, Runner, Timeouts
from oncall_evals.scenarios import select
from oncall_evals.suite import SCENARIOS

RESULTS_DIR = Path(__file__).resolve().parents[3] / "results"


def _cmd_list(_: argparse.Namespace) -> int:
    catalog = load_catalog()
    for s in SCENARIOS:
        fault = catalog.get(s.fault_id)
        truth = fault.truth
        print(f"{s.id:<10} {truth.root_cause_service:<16} {truth.category:<22} {fault.title}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    scenarios = select(SCENARIOS, args.scenarios)
    approve = {s.id for s in select(SCENARIOS, args.approve)} if args.approve else set()
    out = Path(args.out) if args.out else RESULTS_DIR / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    runner = Runner(
        Kubectl(resolve_target()), ControlApi(args.api), load_catalog(),
        Timeouts(investigation_s=args.investigation_timeout),
    )  # fmt: skip
    print(f"results in {out}")
    rows = []
    for scenario in scenarios:
        result = runner.run(scenario, "approve" if scenario.id in approve else "reject", args.force)
        verdict = runner.score(scenario, result)
        result.verdict = verdict.as_dict() if verdict else None
        (out / f"{scenario.id}.json").write_text(
            json.dumps(dataclasses.asdict(result), indent=1, default=str)
        )
        rows.extend(report.rows_from([dataclasses.asdict(result)]))
    print()
    print(report.table(rows))
    print()
    print(report.summary(rows))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    results = [json.loads(f.read_text()) for f in _result_files(args.paths)]
    rows = report.rows_from(results)
    print(report.table(rows))
    print()
    print(report.summary(rows))
    return 0


def _result_files(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        p = Path(path)
        files.extend(sorted(p.glob("*.json")) if p.is_dir() else [p])
    return files


def _cmd_judge(args: argparse.Namespace) -> int:
    from oncall_evals import faithfulness  # imports DeepEval: only this command needs it
    from oncall_evals.judge import OpenRouterJudge
    from oncall_evals.runner import parse_events

    model = OpenRouterJudge(model=args.model)
    print(f"judge model: {model.get_model_name()}")
    for path in _result_files(args.paths):
        result = json.loads(path.read_text())
        cases = faithfulness.cases(parse_events(result.get("events") or []))
        if not cases:
            print(f"{path.stem}: nothing to judge")
            continue
        result["faithfulness"] = [faithfulness.judge(c, model) for c in cases]
        path.write_text(json.dumps(result, indent=1, default=str))
        scores = ", ".join(f"{f['case']} {f['score']:.2f}" for f in result["faithfulness"])
        print(f"{path.stem}: {scores}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="oncall-evals", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list the scenarios")
    p = sub.add_parser("run", help="run scenarios against the live cluster")
    p.add_argument("--scenarios", default="all", help="'all' or comma-separated ids")
    p.add_argument("--approve", default="", help="scenarios whose fix is approved and executed")
    p.add_argument("--api", default="http://localhost:8090", help="control-api (make port-forward)")
    p.add_argument("--out", help="directory for the per-scenario JSON results")
    p.add_argument("--investigation-timeout", type=int, default=900)
    p.add_argument("--force", action="store_true", help="skip waiting for a clean baseline")
    p = sub.add_parser("judge", help="score saved results for faithfulness with DeepEval")
    p.add_argument("paths", nargs="+", help="result files or directories (updated in place)")
    p.add_argument("--model", help="OpenRouter model for the judge (default: the agent's)")
    p = sub.add_parser("report", help="summarize saved results")
    p.add_argument("paths", nargs="+", help="result files or directories")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {"list": _cmd_list, "run": _cmd_run, "judge": _cmd_judge, "report": _cmd_report}
    try:
        return handlers[args.command](args)
    except (TargetError, KubectlError, KeyError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
