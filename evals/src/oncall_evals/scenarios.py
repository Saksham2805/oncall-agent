"""Scenarios: a catalogued fault, optionally with its mechanism changed (another flag
variant), and extra ground-truth allowances. One fault can back several scenarios."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from oncall_chaos.catalog import Catalog, Fault


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    fault_id: str
    override: dict[str, Any] = Field(default_factory=dict, description="Mechanism fields to change")
    accept_categories: list[str] = Field(
        default_factory=list,
        description="Categories that also count as right, besides the fault's own",
    )
    restart_after: list[str] = Field(
        default_factory=list,
        description="Deployments to restart after reverting, for faults that leave one broken",
    )


def resolve_fault(scenario: Scenario, catalog: Catalog) -> Fault:
    """The scenario's fault with its mechanism overrides applied."""
    fault = catalog.get(scenario.fault_id)
    if not scenario.override:
        return fault
    unknown = set(scenario.override) - set(type(fault.mechanism).model_fields)
    if unknown:
        raise ValueError(
            f"{scenario.id}: {sorted(unknown)} are not fields of the fault's mechanism"
        )
    mechanism = fault.mechanism.model_copy(update=scenario.override)
    return fault.model_copy(update={"mechanism": mechanism})


def select(scenarios: list[Scenario], wanted: str) -> list[Scenario]:
    """`all`, or a comma-separated list of scenario ids."""
    if wanted == "all":
        return scenarios
    by_id = {s.id.lower(): s for s in scenarios}
    chosen = []
    for raw in wanted.split(","):
        key = raw.strip().lower()
        if key not in by_id:
            raise KeyError(
                f"unknown scenario '{raw.strip()}'; known: {', '.join(s.id for s in scenarios)}"
            )
        chosen.append(by_id[key])
    return chosen
