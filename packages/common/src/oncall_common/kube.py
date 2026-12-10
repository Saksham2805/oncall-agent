"""Minimal Kubernetes API client over httpx.

In a pod it uses the mounted ServiceAccount (token re-read on every request, so projected
token rotation just works). Outside a cluster, point it at ``kubectl proxy`` (no auth).
We only need a handful of verbs, so this avoids the full kubernetes client.
"""

import os
from pathlib import Path
from typing import Any

import httpx

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


class KubeError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}")
        self.status = status


class KubeClient:
    def __init__(
        self,
        base_url: str | None = None,
        token_file: Path | None = None,
        ca_file: Path | None = None,
        timeout_s: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if base_url is None:
            host = os.environ.get("KUBERNETES_SERVICE_HOST")
            port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
            if not host:
                raise RuntimeError(
                    "not in a cluster: set a Kubernetes API URL (e.g. kubectl proxy)"
                )
            base_url = f"https://{host}:{port}"
            token_file = token_file or SA_DIR / "token"
            ca_file = ca_file or SA_DIR / "ca.crt"
        self._token_file = token_file
        verify: str | bool = str(ca_file) if ca_file else True
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout_s, verify=verify, transport=transport
        )

    def _headers(self, content_type: str | None = None) -> dict[str, str]:
        headers = {"accept": "application/json"}
        if self._token_file is not None:
            headers["authorization"] = f"Bearer {self._token_file.read_text().strip()}"
        if content_type:
            headers["content-type"] = content_type
        return headers

    def _check(self, response: httpx.Response) -> Any:
        if response.status_code >= 400:
            try:
                message = response.json().get("message", response.text)
            except ValueError:
                message = response.text
            raise KubeError(response.status_code, message[:500])
        return response.json()

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._check(self._http.get(path, params=params, headers=self._headers()))

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._check(self._http.post(path, json=body, headers=self._headers()))

    def patch(self, path: str, body: dict[str, Any], strategic: bool = True) -> Any:
        content_type = (
            "application/strategic-merge-patch+json"
            if strategic
            else "application/merge-patch+json"
        )
        return self._check(self._http.patch(path, json=body, headers=self._headers(content_type)))

    def put(self, path: str, body: dict[str, Any]) -> Any:
        return self._check(self._http.put(path, json=body, headers=self._headers()))

    def close(self) -> None:
        self._http.close()
