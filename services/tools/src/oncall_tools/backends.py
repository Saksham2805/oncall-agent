"""HTTP clients for the observability backends. Each raises BackendError with a short,
model-readable message instead of a stack trace."""

from typing import Any

import httpx


class BackendError(RuntimeError):
    pass


class _Http:
    def __init__(
        self, base_url: str, timeout_s: float, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._name = type(self).__name__.removesuffix("Client").lower()
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport
        )

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        try:
            response = self._http.get(path, params=params)
        except httpx.HTTPError as exc:
            raise BackendError(f"{self._name} unreachable: {exc}") from exc
        if response.status_code >= 400:
            raise BackendError(
                f"{self._name} returned {response.status_code}: {response.text[:300]}"
            )
        return response.json()


class PrometheusClient(_Http):
    def query(self, expr: str, at: float | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": expr}
        if at is not None:
            params["time"] = at
        data = self._get("/api/v1/query", params)["data"]
        return data["result"] if data["resultType"] == "vector" else []

    def query_range(
        self, expr: str, start: float, end: float, step_s: float
    ) -> list[dict[str, Any]]:
        data = self._get(
            "/api/v1/query_range", {"query": expr, "start": start, "end": end, "step": step_s}
        )["data"]
        return data["result"]

    def scalar(self, expr: str, at: float | None = None) -> float | None:
        """First sample of a vector query, or None if empty / NaN."""
        result = self.query(expr, at)
        if not result:
            return None
        value = float(result[0]["value"][1])
        return None if value != value else value  # NaN check


class LokiClient(_Http):
    def query_range(
        self, logql: str, start: float, end: float, limit: int, direction: str = "backward"
    ) -> list[dict[str, Any]]:
        data = self._get(
            "/loki/api/v1/query_range",
            {
                "query": logql,
                "start": int(start * 1e9),
                "end": int(end * 1e9),
                "limit": limit,
                "direction": direction,
            },
        )["data"]
        return data["result"]


class TempoClient(_Http):
    def search(self, traceql: str, start: float, end: float, limit: int) -> list[dict[str, Any]]:
        return self._get(
            "/api/search",
            {"q": traceql, "start": int(start), "end": int(end), "limit": limit, "spss": 3},
        ).get("traces", [])

    def trace(self, trace_id: str) -> dict[str, Any]:
        data = self._get(f"/api/v2/traces/{trace_id}", {})
        return data.get("trace", data)
