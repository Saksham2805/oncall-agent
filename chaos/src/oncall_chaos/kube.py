"""Thin kubectl wrapper. Every call carries an explicit kubeconfig and context."""

import json
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from oncall_chaos.target import Target

Runner = Callable[[Sequence[str], str | None], str]


class KubectlError(RuntimeError):
    pass


def _run(argv: Sequence[str], stdin: str | None) -> str:
    result = subprocess.run(  # noqa: S603 - argv is built from fixed kubectl verbs
        list(argv), input=stdin, capture_output=True, text=True, check=False, timeout=300
    )
    if result.returncode != 0:
        raise KubectlError(f"{' '.join(argv[:6])}...: {result.stderr.strip()}")
    return result.stdout


class Kubectl:
    def __init__(self, target: Target, runner: Runner = _run) -> None:
        self._base = [
            "kubectl",
            "--kubeconfig",
            str(target.kubeconfig),
            "--context",
            target.context,
        ]
        self._runner = runner

    def run(self, *args: str, stdin: str | None = None) -> str:
        return self._runner([*self._base, *args], stdin)

    def get_json(self, *args: str) -> Any:
        return json.loads(self.run("get", *args, "-o", "json"))

    def apply(self, manifest: dict[str, Any]) -> None:
        self.run("apply", "-f", "-", stdin=json.dumps(manifest))

    def delete(self, kind: str, name: str, namespace: str) -> None:
        self.run("delete", kind, name, "-n", namespace, "--ignore-not-found")

    def raw_get(self, path: str) -> Any:
        return json.loads(self.run("get", "--raw", path))
