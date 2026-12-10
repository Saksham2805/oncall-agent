"""Cedar authorization for tool calls.

Model: principal = Agent or Operator (members of Roles), action = the tool (member of the
"read" or "write" action group), resource = the target Namespace. The gateway verifies any
approval token itself and passes only the verdict (approval_valid) into the context.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cedarpy

POLICY_DIR = Path(__file__).with_name("policies")


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str


@dataclass(frozen=True)
class Principal:
    type: str  # Agent | Operator
    id: str
    roles: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.type}::{self.id}"


def load_catalog(path: Path = POLICY_DIR / "tools.json") -> dict[str, str]:
    raw = json.loads(path.read_text())
    return {tool: group for group in ("read", "write") for tool in raw[group]}


def build_schema(catalog: dict[str, str]) -> dict[str, Any]:
    applies = {
        "principalTypes": ["Agent", "Operator"],
        "resourceTypes": ["Namespace"],
        "context": {"type": "ToolContext"},
    }
    actions: dict[str, Any] = {"read": {}, "write": {}}
    for tool, group in catalog.items():
        actions[tool] = {"memberOf": [{"id": group}], "appliesTo": applies}
    return {
        "": {
            "entityTypes": {
                "Role": {},
                "Agent": {"memberOfTypes": ["Role"]},
                "Operator": {"memberOfTypes": ["Role"]},
                "Namespace": {},
            },
            "commonTypes": {
                "ToolContext": {
                    "type": "Record",
                    "attributes": {
                        "dry_run": {"type": "Boolean"},
                        "approval_valid": {"type": "Boolean"},
                        "replicas": {"type": "Long", "required": False},
                    },
                }
            },
            "actions": actions,
        }
    }


class PolicyEngine:
    def __init__(self, namespace: str, policy_dir: Path = POLICY_DIR) -> None:
        self.namespace = namespace
        self.catalog = load_catalog(policy_dir / "tools.json")
        text = (policy_dir / "oncall.cedar").read_text()
        self.schema = build_schema(self.catalog)
        validation = cedarpy.validate_policies(text, json.dumps(self.schema))
        if not validation.validation_passed:
            raise ValueError(f"Cedar policies fail schema validation: {validation.errors}")
        self._policies = cedarpy.PolicySet.from_str(text) if hasattr(cedarpy, "PolicySet") else text
        self._ids = self._policy_ids(text)
        self._action_entities = [
            {"uid": {"type": "Action", "id": group}, "attrs": {}, "parents": []}
            for group in ("read", "write")
        ] + [
            {
                "uid": {"type": "Action", "id": tool},
                "attrs": {},
                "parents": [{"type": "Action", "id": group}],
            }
            for tool, group in self.catalog.items()
        ]

    @staticmethod
    def _policy_ids(text: str) -> dict[str, str]:
        """Map Cedar's positional ids (policy0, ...) to our @id annotations."""
        parsed = json.loads(cedarpy.policies_to_json_str(text))
        return {
            pid: policy.get("annotations", {}).get("id", pid)
            for pid, policy in parsed.get("staticPolicies", {}).items()
        }

    def group_of(self, tool: str) -> str | None:
        return self.catalog.get(tool)

    def decide(self, principal: Principal, tool: str, context: dict[str, Any]) -> Decision:
        if tool not in self.catalog:
            return Decision(False, f"tool '{tool}' is not in the gateway catalog")
        entities = [
            *self._action_entities,
            *(
                {"uid": {"type": "Role", "id": r}, "attrs": {}, "parents": []}
                for r in principal.roles
            ),
            {
                "uid": {"type": principal.type, "id": principal.id},
                "attrs": {},
                "parents": [{"type": "Role", "id": r} for r in principal.roles],
            },
            {"uid": {"type": "Namespace", "id": self.namespace}, "attrs": {}, "parents": []},
        ]
        request = {
            "principal": {"type": principal.type, "id": principal.id},
            "action": {"type": "Action", "id": tool},
            "resource": {"type": "Namespace", "id": self.namespace},
            "context": context,
        }
        result = cedarpy.is_authorized(request, self._policies, entities)
        reasons = [self._ids.get(str(r), str(r)) for r in result.diagnostics.reasons]
        errors = list(result.diagnostics.errors)
        if result.decision == cedarpy.Decision.Allow:
            return Decision(True, "permitted by " + ", ".join(reasons))
        if errors:
            return Decision(False, "policy evaluation error: " + "; ".join(errors)[:300])
        if reasons:  # a forbid matched
            return Decision(False, "forbidden by " + ", ".join(reasons))
        return Decision(False, "no policy permits this call")
