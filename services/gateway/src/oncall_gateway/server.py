"""Gateway server: one MCP endpoint (/mcp) in front of the tool and action servers."""

import json
from typing import Literal

from fastmcp import FastMCP
from fastmcp.server.auth import TokenVerifier
from fastmcp.server.providers.proxy import ProxyClient, ProxyProvider
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from oncall_common import DataPlaneSettings, configure_logging, configure_telemetry
from oncall_common.db.session import build_engine, build_session_factory
from oncall_common.kube import KubeClient
from oncall_gateway.audit import AuditLog
from oncall_gateway.auth import KubernetesTokenVerifier, PrincipalMapping, StaticTokenVerifier
from oncall_gateway.middleware import GatewayMiddleware
from oncall_gateway.policy import PolicyEngine, Principal
from oncall_gateway.redact import Redactor

DEFAULT_PRINCIPALS = {
    "system:serviceaccount:oncall-system:agent": {
        "type": "Agent", "id": "oncall-agent", "roles": ["investigator", "executor"],
    },
}  # fmt: skip


class GatewaySettings(DataPlaneSettings):
    service_name: str = "gateway"
    tools_url: str = "http://tools.oncall-system.svc:8080/mcp"
    actions_url: str = "http://actions.oncall-system.svc:8080/mcp"
    target_namespace: str = "otel-demo"
    approval_secret: str | None = None
    auth_mode: Literal["kubernetes", "static"] = "kubernetes"
    kube_api_url: str | None = None
    principals_json: str = Field(
        default=json.dumps(DEFAULT_PRINCIPALS),
        description="JSON map: identity -> {type, id, roles}",
    )
    static_tokens_json: str = Field(
        default="{}", description="JSON map token -> identity (auth_mode=static, dev/tests only)"
    )


def build_mapping(settings: GatewaySettings) -> PrincipalMapping:
    raw = json.loads(settings.principals_json)
    return PrincipalMapping(
        {k: Principal(type=v["type"], id=v["id"], roles=tuple(v["roles"])) for k, v in raw.items()}
    )


def build_verifier(settings: GatewaySettings) -> TokenVerifier:
    mapping = build_mapping(settings)
    if settings.auth_mode == "static":
        return StaticTokenVerifier(json.loads(settings.static_tokens_json), mapping)
    return KubernetesTokenVerifier(KubeClient(settings.kube_api_url), mapping)


def build_gateway(
    settings: GatewaySettings,
    verifier: TokenVerifier,
    backends: list[ProxyProvider] | None = None,
) -> FastMCP:
    providers = backends or [
        ProxyProvider(lambda: ProxyClient(settings.tools_url, forward_incoming_headers=False)),
        ProxyProvider(lambda: ProxyClient(settings.actions_url, forward_incoming_headers=False)),
    ]
    middleware = GatewayMiddleware(
        policy=PolicyEngine(settings.target_namespace),
        audit=AuditLog(build_session_factory(build_engine(settings.database_url, pool_size=3))),
        redactor=Redactor(),
        approval_secret=settings.approval_secret,
    )
    mcp = FastMCP(
        "oncall-gateway",
        instructions="Investigation and remediation tools; every call is authorized and audited.",
        auth=verifier,
        providers=providers,
        middleware=[middleware],
    )

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": "gateway"})

    return mcp


def create_app():
    settings = GatewaySettings()
    configure_logging(settings)
    configure_telemetry(settings)
    return build_gateway(settings, build_verifier(settings)).http_app(path="/mcp")
