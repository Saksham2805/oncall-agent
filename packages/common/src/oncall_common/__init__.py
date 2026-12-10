"""Shared building blocks for oncall-agent services."""

from oncall_common.log import configure_logging
from oncall_common.settings import CommonSettings, DataPlaneSettings, Environment
from oncall_common.telemetry import configure_telemetry

__all__ = [
    "CommonSettings",
    "DataPlaneSettings",
    "Environment",
    "configure_logging",
    "configure_telemetry",
]
