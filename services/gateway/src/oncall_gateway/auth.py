"""Who is calling. Two verifiers behind FastMCP's TokenVerifier interface:

- Kubernetes: the caller presents its own projected ServiceAccount token (audience
  "oncall-gateway"); the gateway asks the API server to validate it (TokenReview). No
  shared secrets; this maps to AgentCore Identity on AWS.
- Static: fixed tokens for development and tests only.
"""

import hashlib
import time
from dataclasses import dataclass

import anyio
from fastmcp.server.auth import AccessToken, TokenVerifier

from oncall_common.kube import KubeClient, KubeError
from oncall_gateway.policy import Principal

AUDIENCE = "oncall-gateway"


@dataclass(frozen=True)
class PrincipalMapping:
    """Identity (ServiceAccount username or static token name) to Cedar principal."""

    principals: dict[str, Principal]

    def lookup(self, identity: str) -> Principal | None:
        return self.principals.get(identity)


def principal_to_token(principal: Principal, subject: str, raw: str) -> AccessToken:
    # client_id carries the Cedar principal; roles travel as scopes.
    return AccessToken(
        token=raw,
        client_id=f"{principal.type}::{principal.id}",
        scopes=list(principal.roles),
        subject=subject,
        expires_at=None,
    )


def parse_principal(token: AccessToken) -> Principal:
    type_, _, id_ = token.client_id.partition("::")
    return Principal(type=type_, id=id_, roles=tuple(token.scopes))


class StaticTokenVerifier(TokenVerifier):
    def __init__(self, tokens: dict[str, str], mapping: PrincipalMapping) -> None:
        super().__init__()
        self._tokens = tokens  # token -> identity
        self._mapping = mapping

    async def verify_token(self, token: str) -> AccessToken | None:
        identity = self._tokens.get(token)
        principal = self._mapping.lookup(identity) if identity else None
        return principal_to_token(principal, identity, token) if principal and identity else None


class KubernetesTokenVerifier(TokenVerifier):
    def __init__(
        self, kube: KubeClient, mapping: PrincipalMapping, cache_ttl_s: float = 60.0
    ) -> None:
        super().__init__()
        self._kube = kube
        self._mapping = mapping
        self._ttl = cache_ttl_s
        self._cache: dict[str, tuple[float, AccessToken | None]] = {}

    async def verify_token(self, token: str) -> AccessToken | None:
        key = hashlib.sha256(token.encode()).hexdigest()
        cached = self._cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        result = await anyio.to_thread.run_sync(self._review, token)
        self._cache[key] = (time.monotonic() + self._ttl, result)
        return result

    def _review(self, token: str) -> AccessToken | None:
        try:
            review = self._kube.post(
                "/apis/authentication.k8s.io/v1/tokenreviews",
                {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview",
                 "spec": {"token": token, "audiences": [AUDIENCE]}},
            )  # fmt: skip
        except KubeError:
            return None
        status = review.get("status", {})
        if not status.get("authenticated") or AUDIENCE not in status.get("audiences", [AUDIENCE]):
            return None
        username = status.get("user", {}).get("username", "")
        principal = self._mapping.lookup(username)
        return principal_to_token(principal, username, token) if principal else None
