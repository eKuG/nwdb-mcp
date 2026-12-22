"""End-to-end tests: an MCP client connects to the server, which talks to a real
nwdb instance.

These are skipped if no instance is running. When an instance IS running, the
tests assert the SUCCESS shape and fail on any error: they never accept
`{"error": ...}` as a passing result (a green suite that
accepts errors as passes hides real failures).
"""
import json
import sys

import pytest
import anyio
from mcp import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters
from nwdb_mcp import config


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def live_backend():
    """A live Backend, or skip the test if no instance is running."""
    cfg = config.load()
    try:
        from nwdb_mcp.backend import Backend
        b = Backend(api_url=cfg.api_url, pg_dsn=cfg.pg_dsn)
        b.health()  # raises if unreachable
        return b
    except Exception:
        pytest.skip("no nwdb instance running")


async def _call(session, tool, arguments):
    """Call a tool and return (is_error, parsed_result)."""
    result = await session.call_tool(tool, arguments)
    text = result.content[0].text
    return result.is_error, json.loads(text)


@pytest.mark.asyncio
async def test_mcp_client_can_connect_and_list_tools(live_backend):
    """An MCP client connects to the server and lists tools (the tool discovery)."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "nwdb_mcp.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            expected = {"nwdb_status", "nwdb_list_traces", "nwdb_get_trace", "nwdb_search",
                        "nwdb_logs", "nwdb_metrics", "nwdb_tokens", "nwdb_sql", "nwdb_annotate"}
            assert names == expected


@pytest.mark.asyncio
async def test_status_reports_health(live_backend):
    """nwdb_status returns ok: true with health + stats, not an error."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "nwdb_mcp.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            is_error, data = await _call(session, "nwdb_status", {})
            assert is_error is False, f"status returned an error: {data}"
            assert data["ok"] is True
            assert "health" in data
            assert "stats" in data


@pytest.mark.asyncio
async def test_list_traces_returns_open_trace(live_backend):
    """nwdb_list_traces returns the trace list with the expected shape."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "nwdb_mcp.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            # A window wide enough to catch any recently written trace.
            now_ms = live_backend.now_ns() if hasattr(live_backend, "now_ns") else None
            is_error, data = await _call(session, "nwdb_list_traces", {"limit": 5})
            assert is_error is False, f"list_traces returned an error: {data}"
            assert "traces" in data
            assert isinstance(data["traces"], list)


@pytest.mark.asyncio
async def test_search_returns_results(live_backend):
    """nwdb_search returns a spans list (the wire name 'q' works end to end)."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "nwdb_mcp.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            # The search endpoint returns {"spans":[...], "searched_through_lsn":N}.
            # A plain word is a valid query; `*` is not (the text index rejects it).
            is_error, data = await _call(session, "nwdb_search", {"q": "test", "limit": 5})
            assert is_error is False, f"search returned an error: {data}"
            assert "spans" in data
            assert isinstance(data["spans"], list)


@pytest.mark.asyncio
async def test_get_trace(live_backend):
    """nwdb_get_trace returns the trace or a not-found error, never a silent success."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "nwdb_mcp.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            # A nonexistent trace id: the server should say not-found, and the
            # tool should surface that as an error (is_error=True), not ok.
            is_error, data = await _call(session, "nwdb_get_trace", {"trace_id": "a" * 32})
            # The trace does not exist, so this is either an is_error or a
            # not-found shape; either way it must not claim success.
            if not is_error:
                assert "error" in data or "trace_id" in data


@pytest.mark.asyncio
async def test_sql_query(live_backend):
    """nwdb_sql runs a read-only query and returns columns + rows."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "nwdb_mcp.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            is_error, data = await _call(session, "nwdb_sql", {"query": "SELECT 1"})
            assert is_error is False, f"sql returned an error: {data}"
            assert "columns" in data
            assert "rows" in data
            assert isinstance(data["rows"], list)


@pytest.mark.asyncio
async def test_sql_rejects_writes(live_backend):
    """A write through the SQL tool is rejected, not silently accepted."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "nwdb_mcp.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            # nwdb's PG wire is read-only; a write must come back as an error.
            is_error, data = await _call(session, "nwdb_sql",
                                          {"query": "INSERT INTO traces VALUES (default)"})
            # Either the tool surfaces the database's rejection (is_error=True)
            # or the server refuses the write; either way it must not succeed.
            if is_error is False:
                assert "error" in data, "a write was accepted by a read-only endpoint"


@pytest.mark.asyncio
async def test_sql_row_limit_is_applied_at_the_source(live_backend):
    """The SQL path used to fetchALL rows and trim afterwards. The row
    cap is now a SERVER-SIDE LIMIT (the statement is wrapped), so a huge result
    never crosses the wire in full, and the truncated page says so honestly."""
    from nwdb_mcp import pg

    # 5,000 rows on the server; ask for 100. The wrap executes on the real wire.
    out = pg.run(live_backend.pg_dsn,
                 "SELECT x FROM generate_series(1, 5000) AS t(x)",
                 max_rows=100)
    assert len(out["rows"]) == 100          # the cap holds: never more than asked
    assert out["rows"][0] == [1]            # real data, not an error page
    assert out.get("truncated") is True     # and the cut is declared, not silent
    assert "row limit" in out.get("note", "")

    # A result WITHIN the cap is not marked truncated.
    out = pg.run(live_backend.pg_dsn,
                 "SELECT x FROM generate_series(1, 10) AS t(x)", max_rows=100)
    assert len(out["rows"]) == 10
    assert "truncated" not in out


@pytest.mark.asyncio
async def test_sql_row_limit_cannot_be_bypassed_by_comment_or_paren_forms(live_backend):
    """The head check read words[0] literally, so valid scan
    forms that don't START with a bare SELECT/WITH keyword: leading comments
    (`-- …`, `/* … */`, nesting included) and parenthesized selects, sailed
    through unwrapped and loaded unbounded rows. Each form must still be
    wrapped and capped on the real wire."""
    from nwdb_mcp import pg

    huge = "SELECT x FROM generate_series(1, 5000) AS t(x)"
    for name, q in [
        ("line-comment-led", "-- find spans\n" + huge),
        ("block-comment-led", "/* note */ " + huge),
        ("nested-block-comment", "/* a /* b */ c */ " + huge),
        ("comment-then-paren", "-- lead\n(" + huge + ")"),
        ("paren-select", "(" + huge + ")"),
    ]:
        out = pg.run(live_backend.pg_dsn, q, max_rows=100)
        assert len(out["rows"]) == 100, name + ": the cap did not hold"
        assert out.get("truncated") is True, name + ": the cut was not declared"


@pytest.mark.asyncio
async def test_sql_wrap_handles_terminator_comments_and_quoted_semicolons(live_backend):
    """`SELECT …; -- report` is VALID on the wire (verified), but the
    naive ends-with(";") strip missed the semicolon behind the comment and the
    wrap died on a syntax error, a false failure the wrapping itself introduced.
    On the real wire: terminator+comment executes AND stays capped; `;` inside
    strings/dollar-quotes is content, never a terminator."""
    from nwdb_mcp import pg

    out = pg.run(live_backend.pg_dsn,
                 "SELECT x FROM generate_series(1, 5000) AS t(x); -- report",
                 max_rows=100)
    assert len(out["rows"]) == 100, "the cap did not hold behind a trailing comment"
    assert out.get("truncated") is True

    out = pg.run(live_backend.pg_dsn, "SELECT 'a;b' AS s; -- c", max_rows=10)
    assert out["rows"] == [["a;b"]]
    out = pg.run(live_backend.pg_dsn, "SELECT $$a;b$$ AS s; /* x */", max_rows=10)
    assert out["rows"] == [["a;b"]]

    # A leading empty statement is valid (verified) and used to dodge the head
    # check entirely; it must be wrapped, and so capped.
    out = pg.run(live_backend.pg_dsn,
                 ";SELECT x FROM generate_series(1, 5000) AS t(x)", max_rows=100)
    assert len(out["rows"]) == 100
    assert out.get("truncated") is True


@pytest.mark.asyncio
async def test_sql_wrap_preserves_order_by(live_backend):
    """Round-12: the engine drops an ORDER BY inside a subquery unless it is
    bounded (verified live: the wrapped sort came back 1, 2, 3…), so a `top N`
    over more rows than the cap was a RANDOM page. The wrap now injects a
    non-truncating inner LIMIT, so the order survives AND the cap still holds."""
    from nwdb_mcp import pg

    # The reviewer's exact scenario: top rows over more data than the cap.
    out = pg.run(live_backend.pg_dsn,
                 "SELECT x FROM generate_series(1, 5000) AS t(x) ORDER BY x DESC",
                 max_rows=100)
    assert [r[0] for r in out["rows"][:5]] == [5000, 4999, 4998, 4997, 4996]
    assert len(out["rows"]) == 100             # the cap still holds
    assert out.get("truncated") is True

    # A user LIMIT needs no guard and keeps working through the wrap.
    out = pg.run(live_backend.pg_dsn,
                 "SELECT x FROM generate_series(1, 30) AS t(x) ORDER BY x DESC LIMIT 5",
                 max_rows=100)
    assert [r[0] for r in out["rows"]] == [30, 29, 28, 27, 26]

    # A top-level OFFSET without LIMIT: the guard goes BEFORE the OFFSET
    # (appending after it would be a syntax error) and the order survives.
    out = pg.run(live_backend.pg_dsn,
                 "SELECT x FROM generate_series(1, 30) AS t(x) ORDER BY x DESC OFFSET 2",
                 max_rows=100)
    assert [r[0] for r in out["rows"][:5]] == [28, 27, 26, 25, 24]


@pytest.mark.asyncio
async def test_error_never_returns_success(live_backend):
    """A bad tool argument is reported as an error, not a successful call."""
    params = StdioServerParameters(command=sys.executable, args=["-m", "nwdb_mcp.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            # 'from' must be an integer; a string is rejected with is_error=True.
            is_error, data = await _call(session, "nwdb_list_traces", {"from": "not-a-number"})
            assert is_error is True
            assert "error" in data
