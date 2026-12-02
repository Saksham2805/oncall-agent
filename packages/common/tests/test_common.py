import json

import pytest
import structlog
from opentelemetry import trace

from oncall_common import CommonSettings, Environment, configure_logging, configure_telemetry
from oncall_common.telemetry import build_resource


def test_settings_read_prefixed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONCALL_ENVIRONMENT", "aws")
    monkeypatch.setenv("ONCALL_SERVICE_NAME", "ingest")
    monkeypatch.setenv("ONCALL_LOG_JSON", "false")

    settings = CommonSettings(_env_file=None)  # pyright: ignore[reportCallIssue]

    assert settings.environment is Environment.AWS
    assert settings.service_name == "ingest"
    assert settings.log_json is False


def test_resource_carries_service_identity() -> None:
    settings = CommonSettings(service_name="correlator", environment=Environment.TEST)

    attributes = build_resource(settings).attributes

    assert attributes["service.name"] == "correlator"
    assert attributes["deployment.environment"] == "test"


def test_json_logs_include_service_and_trace_ids(capsys: pytest.CaptureFixture[str]) -> None:
    settings = CommonSettings(service_name="ingest", log_json=True)
    configure_logging(settings)
    configure_telemetry(settings)
    tracer = trace.get_tracer(__name__)

    with tracer.start_as_current_span("unit-test"):
        structlog.get_logger().info("alert_received", fingerprint="abc")

    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["event"] == "alert_received"
    assert line["service"] == "ingest"
    assert len(line["trace_id"]) == 32
    assert len(line["span_id"]) == 16
