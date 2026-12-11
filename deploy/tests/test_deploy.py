import os
import subprocess
from pathlib import Path

import yaml

DEPLOY = Path(__file__).resolve().parents[1]
RULES = DEPLOY / "components" / "alert-rules" / "rules.yaml"
TESTBED = ["monitoring", "loki", "tempo", "chaos-mesh", "alert-rules", "otel-demo"]
PRODUCT = [
    "postgres",
    "elasticmq",
    "db-migrate",
    "tools",
    "actions",
    "gateway",
    "agent",
    "ingest",
    "correlator",
    "dispatcher",
    "control-api",
]
COMPONENTS = TESTBED + PRODUCT


def all_rules() -> list[dict]:
    spec = yaml.safe_load(RULES.read_text())["spec"]
    return [rule for group in spec["groups"] for rule in group["rules"]]


def test_every_alert_has_severity_and_a_service_name_source() -> None:
    for rule in all_rules():
        labels = rule.get("labels", {})
        assert labels.get("severity") in {"critical", "warning"}, rule["alert"]
        # service_name is either a static label or produced by label_replace in the expression
        assert "service_name" in labels or "service_name" in rule["expr"], rule["alert"]
        assert {"summary", "description"} <= set(rule["annotations"]), rule["alert"]


def test_alert_names_are_unique() -> None:
    names = [r["alert"] for r in all_rules()]
    assert len(names) == len(set(names))


def test_every_component_has_install_and_uninstall_scripts() -> None:
    for name in COMPONENTS:
        for script in ("install.sh", "uninstall.sh"):
            path = DEPLOY / "components" / name / script
            assert path.is_file(), path
            assert os.access(path, os.X_OK), f"{path} is not executable"


def test_deploy_lists_exactly_the_component_directories() -> None:
    out = subprocess.run(  # noqa: S603
        [str(DEPLOY / "deploy.sh"), "list"], capture_output=True, text=True, check=True
    ).stdout.split()
    on_disk = sorted(p.name for p in (DEPLOY / "components").iterdir() if p.is_dir())
    assert sorted(out) == on_disk


def run_deploy(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    clean = {"PATH": os.environ["PATH"], "HOME": "/nonexistent", **env}
    return subprocess.run(  # noqa: S603
        [str(DEPLOY / "deploy.sh"), *args], capture_output=True, text=True, env=clean, check=False
    )


def test_deploy_refuses_unconfirmed_non_local_target(tmp_path: Path) -> None:
    kubeconfig = tmp_path / "kc"
    kubeconfig.write_text("x")
    result = run_deploy(
        "up", "alert-echo",
        env={"ONCALL_KUBECONFIG": str(kubeconfig), "ONCALL_KUBE_CONTEXT": "gke_prod"},
    )  # fmt: skip
    assert result.returncode != 0
    assert "ONCALL_CONFIRM_CONTEXT" in result.stderr


def test_deploy_rejects_unknown_component() -> None:
    result = run_deploy("up", "nope", env={})
    # Either the component check or the missing-cluster check fires, never an install.
    assert result.returncode != 0
    assert "unknown component" in result.stderr or "cluster-up" in result.stderr


def render(path: Path) -> list[dict]:
    env = {
        "PATH": os.environ["PATH"],
        "ONCALL_IMAGE": "example/app:abc",
        "APP_NAMESPACE": "oncall-system",
        "TARGET_NAMESPACE": "otel-demo",
        "AGENT_MODE": "langgraph",
        "LLM_PROVIDER": "openrouter",
        "ELASTICMQ_CONFIG_HASH": "0" * 16,
    }
    out = subprocess.run(
        ["envsubst", "${ONCALL_IMAGE} ${APP_NAMESPACE} ${TARGET_NAMESPACE} ${AGENT_MODE} ${LLM_PROVIDER} ${ELASTICMQ_CONFIG_HASH}"],  # noqa: S607
        input=path.read_text(), capture_output=True, text=True, check=True, env=env,
    ).stdout  # fmt: skip
    assert "${" not in out, f"unsubstituted variable in {path}"
    return [d for d in yaml.safe_load_all(out) if d]


def pod_specs(docs: list[dict]) -> list[dict]:
    specs = []
    for doc in docs:
        if doc["kind"] in {"Deployment", "StatefulSet", "Job"}:
            specs.append(doc["spec"]["template"]["spec"])
    return specs


def test_deploy_order_matches_dependencies() -> None:
    order = subprocess.run(  # noqa: S603
        [str(DEPLOY / "deploy.sh"), "list"], capture_output=True, text=True, check=True
    ).stdout.split()
    assert order == COMPONENTS
    position = {name: i for i, name in enumerate(order)}
    # stores before their users; agent before the dispatcher that calls it
    assert position["postgres"] < position["db-migrate"] < position["ingest"]
    assert position["elasticmq"] < position["ingest"]
    assert position["agent"] < position["dispatcher"]
    assert position["tools"] < position["gateway"] and position["actions"] < position["gateway"]


def test_dockerfile_copies_every_workspace_package() -> None:
    root = DEPLOY.parent
    members = sorted(str(p.relative_to(root)) for p in root.glob("*/pyproject.toml")) + sorted(
        str(p.relative_to(root)) for p in root.glob("*/*/pyproject.toml")
    )
    dockerfile = (root / "Dockerfile").read_text()
    missing = [m for m in members if f"COPY {m}" not in dockerfile and m != "ui/pyproject.toml"]
    assert not missing, f"Dockerfile does not copy {missing}"


def test_only_the_actions_server_can_write_to_the_target_namespace() -> None:
    writes = {"create", "update", "patch", "delete", "deletecollection"}
    for name in PRODUCT:
        for doc in render(DEPLOY / "components" / name / "manifest.yaml"):
            if doc["kind"] != "Role":
                continue
            verbs = {v for rule in doc["rules"] for v in rule["verbs"]}
            if name != "actions":
                assert not verbs & writes, f"{name} can write: {verbs & writes}"


def test_product_manifests_render_with_limits_and_locked_down_containers() -> None:
    for name in PRODUCT:
        docs = render(DEPLOY / "components" / name / "manifest.yaml")
        namespaced = [d for d in docs if d["kind"] not in {"ClusterRoleBinding", "ClusterRole"}]
        # Roles that grant access to the target system live there; everything else is ours.
        for d in namespaced:
            expected = "otel-demo" if d["kind"] in {"Role", "RoleBinding"} else "oncall-system"
            assert d["metadata"].get("namespace") == expected, (name, d["kind"])
        for spec in pod_specs(docs):
            for container in spec["containers"]:
                resources = container.get("resources", {})
                assert resources.get("requests") and resources.get("limits", {}).get("memory"), name
                if container["image"] == "example/app:abc":  # our image: fully locked down
                    assert spec["securityContext"]["runAsNonRoot"] is True, name
                    sc = container["securityContext"]
                    assert sc["readOnlyRootFilesystem"] is True, name
                    assert sc["allowPrivilegeEscalation"] is False, name
                    assert sc["capabilities"]["drop"] == ["ALL"], name


def test_alertmanager_sends_only_service_alerts_to_ingest_with_a_token() -> None:
    values = yaml.safe_load((DEPLOY / "components" / "monitoring" / "values.yaml").read_text())
    config = values["alertmanager"]["config"]
    assert config["route"]["receiver"] == "null"
    assert config["route"]["routes"][0] == {
        "receiver": "oncall-agent",
        "matchers": ['service_name != ""'],
    }
    webhook = next(r for r in config["receivers"] if r["name"] == "oncall-agent")[
        "webhook_configs"
    ][0]
    assert webhook["url"].startswith("http://ingest.")
    assert webhook["http_config"]["authorization"]["credentials_file"].endswith(
        "oncall-ingest-token/token"
    )
    assert "oncall-ingest-token" in values["alertmanager"]["alertmanagerSpec"]["secrets"]
