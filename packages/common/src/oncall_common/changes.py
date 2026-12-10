"""Change log entries for changes Kubernetes does not record itself (feature flags).

Each change is one small ConfigMap labelled ``oncall-agent/change-record``, so writers
never contend and readers list by label. Deployment changes need no entries: they are read
from ReplicaSet history.
"""

import json
import uuid
from datetime import UTC, datetime
from typing import Any

CHANGE_LABEL = "oncall-agent/change-record"


def build_change_record(
    namespace: str, kind: str, service: str, description: str, actor: str, details: dict[str, Any]
) -> dict[str, Any]:
    now = datetime.now(UTC)
    record = {
        "ts": now.isoformat(),
        "kind": kind,
        "service": service,
        "description": description,
        "actor": actor,
        "details": details,
    }
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": f"change-{now:%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}",
            "namespace": namespace,
            "labels": {CHANGE_LABEL: "true", "oncall-agent/change-kind": kind},
        },
        "data": {"record": json.dumps(record)},
    }


def parse_change_record(configmap: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return json.loads(configmap.get("data", {})["record"])
    except (KeyError, ValueError):
        return None
