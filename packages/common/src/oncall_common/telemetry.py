"""OpenTelemetry tracing bootstrap.

Exports over OTLP/HTTP so the same code sends traces to a local collector
(Phoenix, Jaeger) or to CloudWatch through an OTLP endpoint on AWS.
"""

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from oncall_common.settings import CommonSettings


def build_resource(settings: CommonSettings) -> Resource:
    return Resource.create(
        {
            "service.name": settings.service_name,
            "service.version": settings.service_version,
            "deployment.environment": settings.environment.value,
        }
    )


def configure_telemetry(settings: CommonSettings) -> TracerProvider:
    """Install a global tracer provider; spans are exported only when OTel is enabled."""
    current = trace.get_tracer_provider()
    if isinstance(current, TracerProvider):
        return current

    provider = TracerProvider(resource=build_resource(settings))
    if settings.otel_enabled:
        exporter = OTLPSpanExporter(
            endpoint=f"{settings.otel_exporter_endpoint.rstrip('/')}/v1/traces"
        )
        provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return provider
