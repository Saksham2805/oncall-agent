"""oncall-mcp: talk to the gateway from a terminal.

    oncall-mcp list                                   tools the gateway exposes
    oncall-mcp call TOOL '{"service": "payment"}'     call one tool, print JSON
    oncall-mcp mint-approval TOOL '{...}' --by NAME   operator approval (needs the approval key)
    oncall-mcp export-audit --incident ID --out F     audited calls as JSONL (eval snapshots)

Connection: --url (default $ONCALL_GATEWAY_URL or http://localhost:18082/mcp) and a bearer
token from --token-file or $ONCALL_GATEWAY_TOKEN.
"""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from oncall_common.approvals import mint_approval


def _token(args: argparse.Namespace) -> str:
    if args.token_file:
        return Path(args.token_file).read_text().strip()
    token = os.environ.get("ONCALL_GATEWAY_TOKEN")
    if not token:
        sys.exit("set ONCALL_GATEWAY_TOKEN or pass --token-file")
    return token


def _transport(args: argparse.Namespace) -> StreamableHttpTransport:
    headers = {"x-oncall-incident-id": args.incident} if getattr(args, "incident", None) else {}
    return StreamableHttpTransport(args.url, auth=_token(args), headers=headers)


async def _list(args: argparse.Namespace) -> int:
    async with Client(_transport(args)) as client:
        for tool in await client.list_tools():
            writes = tool.annotations and tool.annotations.read_only_hint is False
            summary = (tool.description or "").splitlines()[0][:90] if tool.description else ""
            print(f"{'W' if writes else 'R'}  {tool.name:28} {summary}")

    return 0


async def _call(args: argparse.Namespace) -> int:
    arguments: dict[str, Any] = json.loads(args.arguments) if args.arguments else {}
    async with Client(_transport(args)) as client:
        result = await client.call_tool(args.tool, arguments, raise_on_error=False)
    if result.is_error:
        text = "\n".join(getattr(b, "text", "") for b in result.content)
        print(f"ERROR: {text}", file=sys.stderr)
        return 1
    payload = (
        result.structured_content
        if result.structured_content is not None
        else [getattr(b, "text", "") for b in result.content]
    )
    print(json.dumps(payload, indent=2, default=str))
    return 0


def _mint(args: argparse.Namespace) -> int:
    secret = os.environ.get("ONCALL_APPROVAL_SECRET")
    if not secret:
        sys.exit("set ONCALL_APPROVAL_SECRET (the approval key) to mint an approval")
    print(
        mint_approval(
            secret,
            args.tool,
            json.loads(args.arguments),
            approved_by=args.by,
            incident_id=args.incident,
        )
    )
    return 0


def _export(args: argparse.Namespace) -> int:
    from sqlalchemy import select

    from oncall_common.db.models import ToolCall
    from oncall_common.db.session import build_engine, build_session_factory
    from oncall_common.settings import DataPlaneSettings

    factory = build_session_factory(build_engine(DataPlaneSettings().database_url, pool_size=1))
    query = select(ToolCall).where(ToolCall.decision == "allow").order_by(ToolCall.ts)
    if args.incident:
        query = query.where(ToolCall.incident_id == args.incident)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with factory() as session, out.open("w") as fh:
        rows = session.scalars(query).all()
        for row in rows:
            fh.write(json.dumps({
                "ts": row.ts.isoformat(), "tool": row.tool, "arguments": row.arguments,
                "is_error": row.is_error, "result": row.result,
            }, default=str) + "\n")  # fmt: skip
    print(f"wrote {len(rows)} tool calls to {out}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="oncall-mcp", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--url", default=os.environ.get("ONCALL_GATEWAY_URL", "http://localhost:18082/mcp")
    )
    parser.add_argument("--token-file")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    call = sub.add_parser("call")
    call.add_argument("tool")
    call.add_argument("arguments", nargs="?")
    call.add_argument("--incident", help="incident id recorded with the call in the audit log")
    mint = sub.add_parser("mint-approval")
    mint.add_argument("tool")
    mint.add_argument("arguments")
    mint.add_argument("--by", required=True, help="who approves")
    mint.add_argument("--incident")
    export = sub.add_parser("export-audit")
    export.add_argument("--incident")
    export.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    if args.command == "mint-approval":
        return _mint(args)
    if args.command == "export-audit":
        return _export(args)
    return asyncio.run(_list(args) if args.command == "list" else _call(args))


if __name__ == "__main__":
    raise SystemExit(main())
