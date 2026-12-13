"""Policy table: who may call what, under which conditions. Cedar decides; these tests pin
the intended behaviour so a policy edit that loosens it fails CI."""

import asyncio
from typing import Any

import pytest
from fastmcp import Client

from oncall_actions.operations import ActionDeps
from oncall_actions.server import build_server as build_actions
from oncall_gateway.policy import PolicyEngine, Principal, load_catalog
from oncall_tools.deps import Deps
from oncall_tools.server import build_server as build_tools

AGENT = Principal("Agent", "oncall-agent", ("investigator", "executor"))
READER = Principal("Agent", "read-only-bot", ("investigator",))
NOBODY = Principal("Agent", "stranger", ())


@pytest.fixture(scope="module")
def engine() -> PolicyEngine:
    return PolicyEngine("otel-demo")


def ctx(dry_run: bool = False, approval_valid: bool = False, **extra: Any) -> dict[str, Any]:
    return {"dry_run": dry_run, "approval_valid": approval_valid, **extra}


@pytest.mark.parametrize(
    ("principal", "tool", "context", "allowed"),
    [
        (AGENT, "get_red_metrics", ctx(), True),
        (READER, "search_logs", ctx(), True),
        (NOBODY, "get_red_metrics", ctx(), False),  # no role, no access
        (AGENT, "rollback_deployment", ctx(dry_run=True), True),  # preview
        (READER, "rollback_deployment", ctx(dry_run=True), True),
        (AGENT, "rollback_deployment", ctx(), False),  # execute without approval
        (AGENT, "rollback_deployment", ctx(approval_valid=True), True),
        (READER, "rollback_deployment", ctx(approval_valid=True), False),  # not an executor
        (AGENT, "scale_deployment", ctx(approval_valid=True, replicas=3), True),
        (AGENT, "scale_deployment", ctx(approval_valid=True, replicas=50), False),  # ceiling
        (AGENT, "scale_deployment", ctx(dry_run=True, replicas=50), False),  # even a preview
        (AGENT, "delete_namespace", ctx(approval_valid=True), False),  # not in catalog
    ],
)
def test_decisions(
    engine: PolicyEngine, principal: Principal, tool: str, context: dict, allowed: bool
) -> None:
    decision = engine.decide(principal, tool, context)
    assert decision.allowed is allowed, decision.reason


def test_reasons_name_the_policy(engine: PolicyEngine) -> None:
    assert engine.decide(AGENT, "get_events", ctx()).reason == "permitted by investigators-read"
    assert engine.decide(
        AGENT, "scale_deployment", ctx(approval_valid=True, replicas=9)
    ).reason == ("forbidden by scale-ceiling")
    assert engine.decide(AGENT, "restart_deployment", ctx()).reason == "no policy permits this call"


def test_catalog_matches_the_servers_and_their_annotations() -> None:
    """Every exposed tool is in the catalog, in the right group, and vice versa."""

    async def listed(server) -> dict[str, bool]:
        async with Client(server) as client:
            return {
                t.name: bool(t.annotations and t.annotations.read_only_hint)
                for t in await client.list_tools()
            }

    tools = build_tools(Deps(None, None, None, None, None, "otel-demo"))  # pyright: ignore[reportArgumentType]
    actions = build_actions(ActionDeps(None, "otel-demo", None, None))  # pyright: ignore[reportArgumentType]
    exposed = {**asyncio.run(listed(tools)), **asyncio.run(listed(actions))}
    catalog = load_catalog()
    assert set(exposed) == set(catalog)
    for name, read_only in exposed.items():
        assert catalog[name] == ("read" if read_only else "write"), name
