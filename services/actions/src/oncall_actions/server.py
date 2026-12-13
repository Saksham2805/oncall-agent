"""The actions server (MCP at /mcp). Separate from the read-only tools so it can run under
its own ServiceAccount, the only identity with write access to the target namespace."""

from functools import partial
from typing import Annotated, Any

import anyio
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from oncall_actions import operations as ops
from oncall_common import DataPlaneSettings, configure_logging, configure_telemetry
from oncall_common.kube import KubeClient, KubeError

WRITE = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}

Deployment = Annotated[str, Field(description="Deployment name in the target namespace")]
DryRun = Annotated[
    bool, Field(description="Only return the plan (default). Executing needs an approval token.")
]
Token = Annotated[
    str | None, Field(description="Approval token from an operator's approval of this exact call")
]


class ActionsSettings(DataPlaneSettings):
    service_name: str = "actions"
    kube_api_url: str | None = None
    target_namespace: str = "otel-demo"
    approval_secret: str | None = None
    flagd_ui_url: str = "http://flagd.otel-demo.svc:4000/api"


async def _run(fn, *args: Any) -> dict[str, Any]:
    try:
        return await anyio.to_thread.run_sync(partial(fn, *args))
    except (ops.ActionError, KubeError) as exc:
        raise ToolError(str(exc)) from exc


def build_server(deps: ops.ActionDeps) -> FastMCP:
    mcp = FastMCP("oncall-actions", instructions="Remediation actions. Always dry-run first.")

    @mcp.tool(annotations=WRITE)
    async def rollback_deployment(
        deployment: Deployment,
        to_revision: Annotated[
            int | None, Field(description="Target revision; default the previous one")
        ] = None,
        dry_run: DryRun = True,
        approval_token: Token = None,
    ) -> dict[str, Any]:
        """Roll a deployment back to an earlier revision (like `kubectl rollout undo`)."""
        return await _run(
            ops.rollback_deployment, deps, deployment, to_revision, dry_run, approval_token
        )

    @mcp.tool(annotations=WRITE)
    async def restart_deployment(
        deployment: Deployment, dry_run: DryRun = True, approval_token: Token = None
    ) -> dict[str, Any]:
        """Rolling restart of a deployment's pods."""
        return await _run(ops.restart_deployment, deps, deployment, dry_run, approval_token)

    @mcp.tool(annotations=WRITE)
    async def scale_deployment(
        deployment: Deployment,
        replicas: Annotated[int, Field(ge=1, le=ops.MAX_REPLICAS)],
        dry_run: DryRun = True,
        approval_token: Token = None,
    ) -> dict[str, Any]:
        """Set a deployment's replica count (1-5)."""
        return await _run(ops.scale_deployment, deps, deployment, replicas, dry_run, approval_token)

    @mcp.tool(annotations=WRITE)
    async def set_feature_flag(
        flag: Annotated[str, Field(description="flagd flag key, e.g. 'paymentFailure'")],
        variant: Annotated[str, Field(description="Variant to make the default, e.g. 'off'")],
        dry_run: DryRun = True,
        approval_token: Token = None,
    ) -> dict[str, Any]:
        """Change a feature flag's default variant."""
        return await _run(ops.set_feature_flag, deps, flag, variant, dry_run, approval_token)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": "actions"})

    return mcp


def create_app():
    settings = ActionsSettings()
    configure_logging(settings)
    configure_telemetry(settings)
    deps = ops.ActionDeps(
        kube=KubeClient(settings.kube_api_url),
        namespace=settings.target_namespace,
        approval_secret=settings.approval_secret,
        flags=ops.FlagConsole(settings.flagd_ui_url),
    )
    return build_server(deps).http_app(path="/mcp")
