"""Fault catalog. Each fault records its ground truth (root cause, acceptable and
forbidden remediations) so evaluation can score the agent against it."""

from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

CATALOG_PATH = Path(__file__).with_name("catalog.yaml")
NAMESPACE = "otel-demo"


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExpectedAlert(Model):
    alertname: str
    service_name: str
    within_s: int = 300


class GroundTruth(Model):
    root_cause_service: str
    category: str
    acceptable_actions: list[str] = Field(default_factory=list)
    forbidden_actions: list[str] = Field(default_factory=list)


class FlagFault(Model):
    kind: Literal["flag"] = "flag"
    flag: str
    variant: str


class BadEnvFault(Model):
    kind: Literal["bad_env"] = "bad_env"
    deployment: str
    env: dict[str, str]


class BadLimitsFault(Model):
    """A rollout that sets a container's memory limit too low: the new pod is OOM-killed."""

    kind: Literal["bad_limits"] = "bad_limits"
    deployment: str
    memory: str


class ChaosMeshFault(Model):
    kind: Literal["chaos_mesh"] = "chaos_mesh"
    manifest: dict[str, Any]


Mechanism = Annotated[
    FlagFault | BadEnvFault | BadLimitsFault | ChaosMeshFault, Field(discriminator="kind")
]


class Fault(Model):
    id: str
    title: str
    mechanism: Mechanism
    expect_alert: ExpectedAlert
    truth: GroundTruth
    notes: str = ""


class Catalog(Model):
    faults: list[Fault]

    def get(self, fault_id: str) -> Fault:
        for fault in self.faults:
            if fault.id.lower() == fault_id.lower():
                return fault
        raise KeyError(f"unknown fault '{fault_id}'; known: {', '.join(f.id for f in self.faults)}")


def load_catalog(path: Path = CATALOG_PATH) -> Catalog:
    catalog = Catalog.model_validate(yaml.safe_load(path.read_text()))
    ids = [f.id.lower() for f in catalog.faults]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate fault ids in catalog")
    return catalog
