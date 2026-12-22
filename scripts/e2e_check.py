"""The containerized end-to-end round-trip: spawn the MCP server over stdio and
drive its tools against a live nwdb instance.

Used by `docker compose run --rm mcp-test` (the server itself is stdio-only, so
this script stands in for an MCP client). The check is a REAL round-trip: it
first ingests a known trace over OTLP gRPC (scripts/ingest_test_trace.py), then
waits for the engine to flush it and asserts the data comes back out through
the MCP tools. Exits non-zero on any failure, a silent pass is how broken
stacks look healthy.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time

from mcp import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters

# The MCP SDK gives the spawned server only a safe-default env (PATH, HOME, ...)
# plus whatever we pass here; it does NOT inherit the full parent environment.
# Without forwarding these, the server silently falls back to its loopback
# defaults and, inside the mcp-test container (where nothing listens on
# 127.0.0.1:4320), every call fails with "Connection refused".
FORWARDED_ENV = ("NWDB_API_ADDR", "NWDB_PG_ADDR", "NWDB_MCP_MAX_TOKENS",
                 "NWDB_MCP_DIGEST")

EXPECTED_TOOLS = {"nwdb_status", "nwdb_list_traces", "nwdb_get_trace", "nwdb_search",
                  "nwdb_logs", "nwdb_metrics", "nwdb_tokens", "nwdb_sql", "nwdb_annotate"}

# The trace scripts/ingest_test_trace.py emits, and the poll bound for waiting
# on it: the engine flushes about every 30 s, so a freshly ingested trace can
# take seconds to tens of seconds to show up in queries. Bounded poll, never a
# fixed long sleep.
INGEST_SERVICE = "test-agent"
INGEST_ROOT_NAME = "root"
INGEST_TIMEOUT_S = 60.0      # subprocess budget for the ingest script itself
POLL_DEADLINE_S = 60.0       # total wait for the trace to become queryable
POLL_INTERVAL_S = 3.0        # sleep between list_traces polls


async def call(session: ClientSession, tool: str, arguments: dict) -> dict:
    """Call a tool; fail loudly on is_error (an error result is never a pass)."""
    result = await session.call_tool(tool, arguments)
    text = result.content[0].text
    data = json.loads(text)
    if result.is_error:
        raise SystemExit(f"{tool} returned an error: {data}")
    return data


def ingest_test_trace() -> None:
    """Run scripts/ingest_test_trace.py as a subprocess (same interpreter), so
    the check has known data to assert on instead of an empty database. The
    script path is resolved from THIS file, not the cwd (the server module is
    located by the package install, likewise cwd-independent). Non-zero exit or
    a timeout is a hard failure with the script's output quoted."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "ingest_test_trace.py")
    endpoint = os.environ.get("NWDB_OTLP_ADDR", "http://127.0.0.1:4317")
    try:
        proc = subprocess.run(
            [sys.executable, script, "--endpoint", endpoint],
            capture_output=True, text=True, timeout=INGEST_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise SystemExit(
            f"e2e_check: ingest script timed out after {INGEST_TIMEOUT_S:.0f}s "
            f"(endpoint {endpoint}).")
    if proc.returncode != 0:
        raise SystemExit(
            f"e2e_check: ingest script failed (exit {proc.returncode}, "
            f"endpoint {endpoint}):\n"
            f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}")
    print(f"ingest: {(proc.stdout or '').strip()}")


async def wait_for_ingested_trace(session: ClientSession) -> dict:
    """Poll nwdb_list_traces until the ingested trace shows up, then return its
    summary. Without this wait an assertion on freshly ingested data would race
    the engine's ~30 s flush; with a fixed sleep it would either flake or waste
    time. Bounded deadline, so a DB that never surfaces the trace still fails."""
    deadline = time.monotonic() + POLL_DEADLINE_S
    while True:
        traces = await call(session, "nwdb_list_traces", {"limit": 100})
        assert isinstance(traces.get("traces"), list), traces
        for t in traces["traces"]:
            if (t.get("root_name") == INGEST_ROOT_NAME
                    and t.get("root_service") == INGEST_SERVICE):
                return t
        if time.monotonic() >= deadline:
            raise SystemExit(
                f"e2e_check: ingested trace (service {INGEST_SERVICE!r}, root "
                f"{INGEST_ROOT_NAME!r}) did not appear in nwdb_list_traces "
                f"within {POLL_DEADLINE_S:.0f}s. The ingest succeeded but the "
                f"data never came back, so the round-trip is broken.")
        await asyncio.sleep(POLL_INTERVAL_S)


async def main() -> None:
    # Fail fast on a missing address, with the cause named. The MCP SDK passes
    # the spawned server ONLY these forwarded vars; if they are absent here the
    # server silently falls back to its 127.0.0.1 defaults and (inside the
    # mcp-test container, where nothing listens on loopback) every call dies
    # with a puzzling "Connection refused". Better to stop now and say why.
    missing = [k for k in ("NWDB_API_ADDR", "NWDB_PG_ADDR") if k not in os.environ]
    if missing:
        raise SystemExit(
            "e2e_check: missing required environment: " + ", ".join(missing)
            + ". Point them at a running NightsWatchDB (e.g. NWDB_API_ADDR="
              "127.0.0.1:4320 NWDB_PG_ADDR=127.0.0.1:4322), or run via "
              "`docker compose run --rm mcp-test`, which sets them. Without "
              "them the server would silently use loopback defaults and this "
              "check would fail later with 'Connection refused'.")

    # Ingest BEFORE the query assertions, and before spawning the server: the
    # engine flushes about every 30 s, so starting now lets the data settle
    # while the session initializes. This is what turns every assertion below
    # from vacuous ([] is a list too) into a real round-trip check.
    ingest_test_trace()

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

            # The real assertion: the ingested trace must show up, and opening
            # it must return actual spans. An empty DB passes `isinstance([],
            # list)` and proves nothing; these two checks cannot.
            match = await wait_for_ingested_trace(session)
            print(f"list_traces: found ingested trace {match['trace_id']} "
                  f"(span_count={match.get('span_count')})")

            got = await call(session, "nwdb_get_trace",
                             {"trace_id": match["trace_id"]})
            assert got.get("span_count", 0) >= 1, (
                f"nwdb_get_trace on {match['trace_id']} returned no spans: {got}")
            print(f"get_trace: span_count={got['span_count']}, "
                  f"returned_spans={got.get('returned_spans')}")

            sql = await call(session, "nwdb_sql", {"query": "SELECT 1"})
            assert isinstance(sql.get("rows"), list), sql
            print(f"sql: rows={sql['rows']}")

            logs = await call(session, "nwdb_logs", {"limit": 5})
            assert isinstance(logs.get("logs"), list), logs
            print(f"logs: {len(logs['logs'])} line(s)")

    print("E2E OK: the MCP server and nwdb work end to end.")


if __name__ == "__main__":
    asyncio.run(main())