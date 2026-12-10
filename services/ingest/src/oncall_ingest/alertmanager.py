"""Alertmanager webhook payload (version 4) and its normalization into our alert record."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# Alertmanager uses the zero time for "no end" on firing alerts.
ZERO_TIME_PREFIX = "0001-01-01"
SERVICE_LABELS = ("service_name", "service", "job")


class WebhookAlert(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: datetime = Field(alias="startsAt")
    ends_at: str | None = Field(default=None, alias="endsAt")
    generator_url: str | None = Field(default=None, alias="generatorURL")
    fingerprint: str | None = None


class WebhookPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: str = "4"
    status: Literal["firing", "resolved"]
    receiver: str = ""
    alerts: list[WebhookAlert]


@dataclass(frozen=True)
class NormalizedAlert:
    fingerprint: str
    alertname: str
    service: str
    severity: str
    status: str
    summary: str | None
    labels: dict[str, Any]
    annotations: dict[str, Any]
    generator_url: str | None
    starts_at: datetime
    ends_at: datetime | None


def compute_fingerprint(labels: dict[str, str]) -> str:
    """Stable identity of an alert series: its full label set (what Alertmanager hashes too)."""
    canonical = json.dumps(sorted(labels.items()), separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def normalize(alert: WebhookAlert) -> NormalizedAlert:
    labels = alert.labels
    service = next((labels[k] for k in SERVICE_LABELS if labels.get(k)), "unknown")
    ends_at = None
    if alert.ends_at and not alert.ends_at.startswith(ZERO_TIME_PREFIX):
        ends_at = datetime.fromisoformat(alert.ends_at.replace("Z", "+00:00"))
    return NormalizedAlert(
        fingerprint=alert.fingerprint or compute_fingerprint(labels),
        alertname=labels.get("alertname", "unknown"),
        service=service,
        severity=labels.get("severity", "warning"),
        status=alert.status,
        summary=alert.annotations.get("summary"),
        labels=dict(labels),
        annotations=dict(alert.annotations),
        generator_url=alert.generator_url,
        starts_at=alert.starts_at,
        ends_at=ends_at,
    )
