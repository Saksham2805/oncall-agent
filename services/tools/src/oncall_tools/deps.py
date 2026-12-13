"""Everything a tool needs, injected so tests can swap in fakes."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import Session, sessionmaker

from oncall_common.kube import KubeClient
from oncall_tools.backends import LokiClient, PrometheusClient, TempoClient
from oncall_tools.embeddings import Embedder


@dataclass
class Deps:
    prom: PrometheusClient
    loki: LokiClient
    tempo: TempoClient
    kube: KubeClient
    sessions: sessionmaker[Session] | None
    namespace: str
    max_window_minutes: int = 360
    embedder: Embedder | None = None  # None: keyword-only search
    now: Callable[[], float] = field(default=time.time)

    def window(self, minutes: int) -> int:
        if minutes < 1 or minutes > self.max_window_minutes:
            raise ValueError(f"minutes must be between 1 and {self.max_window_minutes}")
        return minutes
