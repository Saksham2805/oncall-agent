"""The gateway end to end over HTTP: tools and actions servers behind it, real Postgres for
the audit log. Backends are fakes; everything between the client and them is real."""

import asyncio
import json
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from oncall_actions.operations import ActionDeps
from oncall_actions.server import build_server as build_actions
from oncall_common.approvals import mint_approval
from oncall_common.db.models import ToolCall
from oncall_gateway.server import GatewaySettings, build_gateway, build_verifier
from oncall_tools.deps import Deps
from oncall_tools.server import build_server as build_tools

SECRET = "integration-approval-key-0123456789"
NOW = time.time()


class FakeLoki:
    def query_range(
        self, logql: str, start: float, end: float, limit: int, direction: str = "backward"
    ) -> list:
        line = "charge failed for bob@example.com card 4111 1111 1111 1111"
        return [{"stream": {"detected_level": "error"}, "values": [[str(int(NOW * 1e9)), line]]}]


class FakeKube:
    def __init__(self) -> None:
        self.writes: list[tuple[str, str]] = []

    def get(self, path: str, params: dict | None = None) -> Any:
        return {"metadata": {}, "spec": {"replicas": 1, "template": {}}}

    def patch(self, path: str, body: dict, strategic: bool = True) -> Any:
        self.writes.append(("PATCH", path))
        return body


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app: Any) -> tuple[str, uvicorn.Server]:
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}/mcp", server


@pytest.fixture(scope="module")
def kube() -> FakeKube:
    return FakeKube()


@pytest.fixture(scope="module")
def gateway_url(database_url: str, kube: FakeKube) -> Iterator[str]:
    tools = build_tools(Deps(None, FakeLoki(), None, None, None, "otel-demo", now=lambda: NOW))  # pyright: ignore[reportArgumentType]
    actions = build_actions(ActionDeps(kube, "otel-demo", SECRET, None))  # pyright: ignore[reportArgumentType]
    tools_url, tools_srv = serve(tools.http_app(path="/mcp"))
    actions_url, actions_srv = serve(actions.http_app(path="/mcp"))
    settings = GatewaySettings(
        database_url=database_url,
        tools_url=tools_url,
        actions_url=actions_url,
        approval_secret=SECRET,
        auth_mode="static",
        static_tokens_json=json.dumps({"agent-token": "agent", "reader-token": "reader"}),
        principals_json=json.dumps({
            "agent": {"type": "Agent", "id": "oncall-agent", "roles": ["investigator", "executor"]},
            "reader": {"type": "Agent", "id": "reader", "roles": ["investigator"]},
        }),
        log_json=False,
    )  # fmt: skip
    gateway_url, gateway_srv = serve(
        build_gateway(settings, build_verifier(settings)).http_app(path="/mcp")
    )
    yield gateway_url
    for srv in (gateway_srv, actions_srv, tools_srv):
        srv.should_exit = True


def call(url: str, token: str, tool: str, args: dict, headers: dict | None = None) -> Any:
    async def run() -> Any:
        transport = StreamableHttpTransport(url, auth=token, headers=headers or {})
        async with Client(transport) as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(run())


def text(result: Any) -> str:
    return "\n".join(getattr(b, "text", "") for b in result.content)


def audit(factory: sessionmaker[Session]) -> list[ToolCall]:
    with factory() as session:
        return list(session.scalars(select(ToolCall).order_by(ToolCall.ts)))


def test_read_is_allowed_redacted_and_audited(
    gateway_url: str, factory: sessionmaker[Session]
) -> None:
    incident = str(uuid.uuid4())
    result = call(gateway_url, "agent-token", "search_logs", {"service": "payment", "text": "charge"},
                  headers={"x-oncall-incident-id": incident})  # fmt: skip
    assert not result.is_error, text(result)
    line = result.structured_content["matches"][0]["line"]
    assert line == "charge failed for <EMAIL> card <CARD_NUMBER>"
    assert "bob@example.com" not in text(result)  # the text copy is redacted too
    (row,) = audit(factory)
    assert (row.principal, row.tool, row.decision) == (
        "Agent::oncall-agent",
        "search_logs",
        "allow",
    )
    assert row.redactions == {"EMAIL": 1, "CARD_NUMBER": 1}
    assert str(row.incident_id) == incident
    assert "bob@example.com" not in json.dumps(row.result)


def test_write_without_dry_run_flag_is_only_a_preview(
    gateway_url: str, factory: sessionmaker[Session], kube: FakeKube
) -> None:
    before = len(kube.writes)
    result = call(gateway_url, "agent-token", "restart_deployment", {"deployment": "checkout"})
    assert not result.is_error, text(result)
    assert result.structured_content["dry_run"] is True
    assert len(kube.writes) == before
    assert audit(factory)[0].arguments["dry_run"] is True


def test_execution_needs_an_approval_which_works_once(
    gateway_url: str, factory: sessionmaker[Session], kube: FakeKube
) -> None:
    args = {"deployment": "checkout", "dry_run": False}
    denied = call(gateway_url, "agent-token", "restart_deployment", args)
    assert denied.is_error and "no approval token" in text(denied)

    token = mint_approval(
        SECRET, "restart_deployment", {"deployment": "checkout"}, approved_by="alice"
    )
    before = len(kube.writes)
    ok = call(gateway_url, "agent-token", "restart_deployment", {**args, "approval_token": token})
    assert not ok.is_error, text(ok)
    assert ok.structured_content["approved_by"] == "alice"
    assert len(kube.writes) == before + 1

    reused = call(
        gateway_url, "agent-token", "restart_deployment", {**args, "approval_token": token}
    )
    assert reused.is_error and "already been used" in text(reused)
    assert len(kube.writes) == before + 1

    rows = audit(factory)
    assert [r.decision for r in rows] == ["deny", "allow", "deny"]
    assert rows[1].approval_jti and token not in json.dumps(rows[1].arguments)


def test_approval_for_other_arguments_or_a_non_executor_is_denied(
    gateway_url: str, factory: sessionmaker[Session], kube: FakeKube
) -> None:
    token = mint_approval(SECRET, "restart_deployment", {"deployment": "cart"}, approved_by="alice")
    wrong_args = call(gateway_url, "agent-token", "restart_deployment",
                      {"deployment": "checkout", "dry_run": False, "approval_token": token})  # fmt: skip
    assert wrong_args.is_error and "does not match" in text(wrong_args)

    token = mint_approval(
        SECRET, "restart_deployment", {"deployment": "checkout"}, approved_by="alice"
    )
    reader = call(gateway_url, "reader-token", "restart_deployment",
                  {"deployment": "checkout", "dry_run": False, "approval_token": token})  # fmt: skip
    assert reader.is_error and "no policy permits" in text(reader)
    assert all(r.decision == "deny" for r in audit(factory))


def test_unknown_token_is_rejected(gateway_url: str, factory: sessionmaker[Session]) -> None:
    with pytest.raises(Exception):  # noqa: B017 - the transport reports the 401 generically
        call(gateway_url, "made-up-token", "get_events", {})
    assert audit(factory) == []
