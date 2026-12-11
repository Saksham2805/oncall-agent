"""The agent's view of the MCP gateway: tool definitions for the model, and calls that carry
the incident and investigation ids so the gateway's audit log links each call to this run."""

import json
from dataclasses import dataclass
from typing import Any, Protocol

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

MAX_RESULT_CHARS = 12_000  # per tool result fed back to the model


@dataclass
class ToolOutcome:
    text: str
    is_error: bool


class Toolbox(Protocol):
    async def definitions(self) -> dict[str, dict[str, Any]]: ...

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome: ...


class GatewayToolbox:
    def __init__(self, url: str, token: str, incident_id: str, investigation_id: str) -> None:
        self._transport = StreamableHttpTransport(
            url,
            auth=token,
            headers={
                "x-oncall-incident-id": incident_id,
                "x-oncall-investigation-id": investigation_id,
            },
        )
        self._client = Client(self._transport)
        self._defs: dict[str, dict[str, Any]] | None = None

    async def __aenter__(self) -> "GatewayToolbox":
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.__aexit__(*exc)

    async def definitions(self) -> dict[str, dict[str, Any]]:
        if self._defs is None:
            self._defs = {
                t.name: {
                    "name": t.name,
                    "description": (t.description or "")[:1024],
                    "input_schema": t.input_schema,
                }
                for t in await self._client.list_tools()
            }
        return self._defs

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        result = await self._client.call_tool(name, arguments, raise_on_error=False)
        if result.structured_content is not None and not result.is_error:
            text = json.dumps(result.structured_content, default=str)
        else:
            text = "\n".join(getattr(b, "text", "") for b in result.content)
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + f" ...[truncated {len(text) - MAX_RESULT_CHARS} chars]"
        return ToolOutcome(text=text, is_error=bool(result.is_error))
