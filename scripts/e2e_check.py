"""The containerized end-to-end round-trip: spawn the MCP server over stdio and
drive its tools against a live nwdb instance.

Used by `docker compose run --rm mcp-test` (the server itself is stdio-only, so
this script stands in for an MCP client). Deliberately dependency-light: only
the mcp SDK and stdlib, both already in the image. Exits non-zero on any
failure — a silent pass is how broken stacks look healthy.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters

# The MCP SDK gives the spawned server only a safe-default env (PATH, HOME, ...)
# plus whatever we pass here — it does NOT inherit the full parent environment.
# Without forwarding these, the server silently falls back to its loopback
# defaults and, inside the mcp-test container (where nothing listens on
# 127.0.0.1:4320), every call fails with "Connection refused".
FORWARDED_ENV = ("NWDB_API_ADDR", "NWDB_PG_ADDR", "NWDB_MCP_MAX_TOKENS",
                 "NWDB_MCP_DIGEST")

EXPECTED_TOOLS = {"nwdb_status", "nwdb_list_traces", "nwdb_get_trace", "nwdb_search",
                  "nwdb_logs", "nwdb_metrics", "nwdb_tokens", "nwdb_sql", "nwdb_annotate"}


async def call(session: ClientSession, tool: str, arguments: dict) -> dict:
    """Call a tool; fail loudly on is_error (an error result is never a pass)."""
    result = await session.call_tool(tool, arguments)
    text = result.content[0].text
    data = json.loads(text)
    if result.is_error:
        raise SystemExit(f"{tool} returned an error: {data}")
    return data


async def main() -> None:
    # Fail fast on a missing address, with the cause named. The MCP SDK passes
    # the spawned server ONLY these forwarded vars; if they are absent here the
    # server silently falls back to its 127.0.0.1 defaults and — inside the
    # mcp-test container, where nothing listens on loopback — every call dies
    # with a puzzling "Connection refused". Better to stop now and say why.
    missing = [k for k in ("NWDB_API_ADDR", "NWDB_PG_ADDR") if k not in os.environ]
    if missing:
        raise SystemExit(
            "e2e_check: missing required environment: " + ", ".join(missing)
            + ". Point them at a running nightswatchDB (e.g. NWDB_API_ADDR="
              "127.0.0.1:4320 NWDB_PG_ADDR=127.0.0.1:4322), or run via "
              "`docker compose run --rm mcp-test`, which sets them. Without "
              "them the server would silently use loopback defaults and this "
              "check would fail later with 'Connection refused'.")

    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "nwdb_mcp.server"],
                                   env={k: os.environ[k] for k in FORWARDED_ENV
                                        if k in os.environ})
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert names == EXPECTED_TOOLS, f"tool set mismatch: {names}"
            print(f"tools listed: {len(names)}")

            status = await call(session, "nwdb_status", {})
            assert status["ok"] is True, status
            print("status: ok")

            traces = await call(session, "nwdb_list_traces", {"limit": 5})
            assert isinstance(traces.get("traces"), list), traces
            print(f"list_traces: {len(traces['traces'])} trace(s)")

            sql = await call(session, "nwdb_sql", {"query": "SELECT 1"})
            assert isinstance(sql.get("rows"), list), sql
            print(f"sql: rows={sql['rows']}")

            logs = await call(session, "nwdb_logs", {"limit": 5})
            assert isinstance(logs.get("logs"), list), logs
            print(f"logs: {len(logs['logs'])} line(s)")

    print("E2E OK: the MCP server and nwdb work end to end.")


if __name__ == "__main__":
    asyncio.run(main())