from pydantic import Field

from oncall_common import DataPlaneSettings


class ToolsSettings(DataPlaneSettings):
    service_name: str = "tools"
    prometheus_url: str = "http://monitoring-kube-prometheus-prometheus.observability.svc:9090"
    loki_url: str = "http://loki.observability.svc:3100"
    tempo_url: str = "http://tempo.observability.svc:3200"
    kube_api_url: str | None = Field(
        default=None, description="Kubernetes API URL; None uses the in-cluster ServiceAccount"
    )
    target_namespace: str = "otel-demo"
    max_window_minutes: int = 360
    http_timeout_s: float = 20.0
    # Local embedding model for semantic search over runbooks and postmortems; the image
    # ships it in embedding_cache_dir. None turns semantic search off (keyword only).
    embedding_model: str | None = "BAAI/bge-small-en-v1.5"
    embedding_cache_dir: str | None = None
    embedding_threads: int = 2
