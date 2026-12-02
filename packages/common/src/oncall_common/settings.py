"""Configuration shared by every service.

All runtime configuration comes from environment variables (or a local ``.env``
file) so the same code runs locally and on AWS with different values. Services
extend ``CommonSettings`` with their own fields.
"""

from enum import StrEnum

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    AWS = "aws"


class CommonSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ONCALL_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Environment = Environment.LOCAL
    service_name: str = "oncall-agent"
    service_version: str = "0.1.0"

    log_level: str = "INFO"
    log_json: bool = True

    otel_enabled: bool = False
    otel_exporter_endpoint: str = Field(
        default="http://localhost:4318",
        description="OTLP/HTTP base endpoint; traces go to <endpoint>/v1/traces",
    )
