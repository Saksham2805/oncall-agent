"""Agent configuration. Models are chosen per graph node so a step can be upgraded alone."""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from oncall_common import DataPlaneSettings

MUSE_EMBER_FREE = "meta/muse-ember-1.1:free"
NODES = ("triage", "investigator", "synthesize", "critic", "recommend", "postmortem")
DEFAULT_MODELS = {"openrouter": MUSE_EMBER_FREE}
DEFAULT_KEY_FILE = Path.home() / ".config" / "oncall" / "openrouter.key"

# USD per million tokens per model, used only to report and cap estimated spend.
# Free models cost nothing; add paid models here (or via ONCALL_PRICES_JSON).
DEFAULT_PRICES: dict[str, dict[str, float]] = {MUSE_EMBER_FREE: {"input": 0.0, "output": 0.0}}


class AgentSettings(DataPlaneSettings):
    service_name: str = "agent"

    llm_provider: Literal["openrouter"] = "openrouter"
    openrouter_api_key: str | None = Field(
        default=None, description="Pods get it from secret oncall-openrouter"
    )
    openrouter_key_file: Path = Field(default=DEFAULT_KEY_FILE, description="Local development")
    openrouter_requests_per_minute: int = 18  # free models allow 20
    models_json: str | None = Field(
        default=None, description="JSON node -> model; default per provider"
    )
    effort_json: str = Field(
        default=json.dumps(
            {
                "triage": "low",
                "investigator": "low",
                "synthesize": "medium",
                "critic": "medium",
                "recommend": "medium",
                "postmortem": "low",
            }
        )
    )
    prices_json: str = Field(default=json.dumps(DEFAULT_PRICES))

    gateway_url: str = "http://localhost:18082/mcp"
    gateway_token_file: Path | None = None
    gateway_token: str | None = Field(
        default=None, description="Dev only; pods use the projected token file"
    )

    # Per-investigation budgets. Exhausting one ends the run with a partial, clearly marked report.
    max_llm_calls: int = 40
    max_tool_calls: int = 60
    max_cost_usd: float = 0.50
    max_tool_calls_per_investigator: int = 6
    # Follow-up rounds the critic may request; the review after the last one is a final review
    # that can only accept or raise concerns. critic_enabled=False skips reviewing altogether.
    max_critic_loops: int = 1
    critic_enabled: bool = True
    wall_time_s: int = 600

    # After an approved fix runs: how long and how often to check that it worked, and how
    # little error is "recovered" (an absolute threshold, not relative to baseline, so it
    # doesn't depend on each fault's own numbers).
    verify_timeout_s: int = 180
    verify_poll_s: int = 20
    verify_error_ratio_max: float = 0.02
    # Total execute attempts allowed per incident (1 = no retry if the first fix doesn't work).
    max_fix_attempts: int = 2

    def models(self) -> dict[str, str]:
        if self.models_json:
            return json.loads(self.models_json)
        return dict.fromkeys(NODES, DEFAULT_MODELS[self.llm_provider])

    def openrouter_key(self) -> str:
        if self.openrouter_api_key:
            return self.openrouter_api_key
        if self.openrouter_key_file.is_file():
            return self.openrouter_key_file.read_text().strip()
        raise RuntimeError("no OpenRouter key: set ONCALL_OPENROUTER_API_KEY or write the key file")

    def efforts(self) -> dict[str, str]:
        return json.loads(self.effort_json)

    def prices(self) -> dict[str, dict[str, Any]]:
        return json.loads(self.prices_json)

    def token(self) -> str:
        if self.gateway_token_file and self.gateway_token_file.is_file():
            return self.gateway_token_file.read_text().strip()
        if self.gateway_token:
            return self.gateway_token
        raise RuntimeError(
            "no gateway token: set ONCALL_GATEWAY_TOKEN_FILE or ONCALL_GATEWAY_TOKEN"
        )
