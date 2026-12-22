"""Tests that the server actually builds, registers tools, and dispatches them.

These import the real server module (not a fake), so a startup crash or a
registration bug fails the test. The SDK doesn't expose an in-process
`.request()` method, so we call the handlers directly (the same callbacks the SDK
would invoke over stdio).
"""
import json
import pytest
from mcp import types
from nwdb_mcp import server


def test_server_builds():
    """The server constructs without crashing (the review's critical finding)."""
    s = server.build_server()
    assert s is not None
    assert s.name == "nwdb-mcp"


def test_tools_are_registered():
    """All 9 tools are registered."""
    names = {t["definition"].name for t in server.TOOLS}
    expected = {"nwdb_status", "nwdb_list_traces", "nwdb_get_trace", "nwdb_search",
                "nwdb_logs", "nwdb_metrics", "nwdb_tokens", "nwdb_sql", "nwdb_annotate"}
    assert names == expected


def test_tool_definitions_have_complete_schema():
    """Every tool has a name, description, and input_schema."""
    for tool in server.TOOLS:
        defn = tool["definition"]
        assert isinstance(defn.name, str)
        assert isinstance(defn.description, str) and len(defn.description) > 10
        assert isinstance(defn.input_schema, dict)


@pytest.mark.asyncio
async def test_on_list_tools_returns_all_tools():
    """The on_list_tools handler returns all 9 tools."""
    s = server.build_server()
    # The SDK's handler signature is (ctx, params); we call it directly.
    entry = s._request_handlers["tools/list"]
    params = types.PaginatedRequestParams()
    result = await entry.handler(None, params)
    # The result is a ListToolsResult object with a .tools attribute.
    names = {t.name for t in result.tools}
    expected = {"nwdb_status", "nwdb_list_traces", "nwdb_get_trace", "nwdb_search",
                "nwdb_logs", "nwdb_metrics", "nwdb_tokens", "nwdb_sql", "nwdb_annotate"}
    assert names == expected


@pytest.mark.asyncio
async def test_on_call_tool_unknown_tool_raises():
    """Calling an unknown tool raises (the server doesn't silently ignore it)."""
    s = server.build_server()
    entry = s._request_handlers["tools/call"]
    params = types.CallToolRequestParams(name="no_such_tool", arguments={})
    with pytest.raises(ValueError):
        await entry.handler(None, params)


@pytest.mark.asyncio
async def test_on_call_tool_dispatches_and_returns_text():
    """A tool call returns the tool's output as TextContent, using the fake
    backend so no live nwdb instance is required."""
    import fake_backend
    from nwdb_mcp import server as srv

    # Inject the fake so the dispatch path runs without a live backend.
    fake = fake_backend.FakeBackend()
    fake.add_trace("t1", [{"attributes": {"gen_ai.prompt": "hello"}}])
    srv._b = fake

    s = srv.build_server()
    entry = s._request_handlers["tools/call"]
    params = types.CallToolRequestParams(name="nwdb_status", arguments={})
    result = await entry.handler(None, params)
    assert hasattr(result, "content")
    assert isinstance(result.content, list)
    assert len(result.content) > 0
    text = result.content[0].text
    assert isinstance(text, str)
    # The status tool returns {"ok": true, ...}
    parsed = json.loads(text)
    assert parsed["ok"] is True


# ---- finding #2: one serializer, config-backed budgets, bounded sql/logs --------------

def test_dispatcher_and_estimator_share_one_serialization():
    """The bytes the dispatcher sends are the bytes the estimator measures:
    non-ASCII must not be escaped on the wire while measured unescaped (or the
    reverse) — both go through serialize.dumps."""
    from nwdb_mcp import serialize, digest
    result = {"text": "héllo wörld 你好", "n": 1}
    wire = serialize.dumps(result)
    assert "héllo" in wire  # ensure_ascii=False: no \\uXXXX escapes
    assert digest._estimate_tokens(result) == len(wire) // 4


def test_max_response_tokens_comes_from_env(monkeypatch):
    """NWDB_MCP_MAX_TOKENS is the default budget — not a hardcoded constant."""
    from nwdb_mcp.config import load
    monkeypatch.setenv("NWDB_MCP_MAX_TOKENS", "777")
    assert load().max_response_tokens == 777


def test_sql_and_logs_responses_are_bounded(monkeypatch):
    """A 200-row SQL result or an oversized logs page is trimmed to the budget,
    the trim is reported honestly, and the logs cursor survives."""
    import fake_backend
    from nwdb_mcp import serialize

    monkeypatch.setenv("NWDB_MCP_MAX_TOKENS", "500")
    server._cfg = None
    try:
        fake = fake_backend.FakeBackend()
        server._b = fake
        fake.sql_results["SELECT huge"] = {
            "columns": ["a"],
            "rows": [["x" * 100] for _ in range(200)],
        }
        out = server.tool_sql({"query": "SELECT huge"})
        assert serialize.estimate_tokens(out) <= 500
        assert out["truncated_to_budget"] is True
        assert 0 < out["rows_shown"] < 200
        assert out["rows_total"] == 200

        # A result that fits is returned untouched (same object shape).
        small = {"columns": ["a"], "rows": [[1]]}
        fake.sql_results["SELECT 1"] = small
        assert server.tool_sql({"query": "SELECT 1"}) == small

        # Logs: trimmed to the budget, and the cursor is RECOMPUTED to the last
        # SHOWN record's key — the backend's `next` points past every record it
        # returned, so keeping it verbatim after a trim would silently skip the
        # undisplayed ones. Nothing shown → no cursor (never one that skips).
        # Newest first: record i carries the key of index 49-i, and the page's
        # `next` is the LAST record's key (the oldest). Zero-padded keys make
        # lexicographic order match the backend's descending key order.
        logs_page = {"logs": [{"key": f"1.0.{49 - i:02d}", "body": "y" * 500,
                               "time_unix_nano": i} for i in range(50)],
                     "next": "1.0.00"}
        out_logs = server._bound(logs_page, "logs", cursor_keys=("next",),
                                 record_cursor_field="key")
        assert serialize.estimate_tokens(out_logs) <= 500
        lo = out_logs["logs_shown"]
        assert 0 < lo < 50
        assert out_logs["next"] == f"1.0.{49 - (lo - 1):02d}"
        # Re-paging from the repaired cursor must not skip any record: every
        # undisplayed key sorts strictly below the new cursor (exclusive `before`).
        assert all(rec["key"] < out_logs["next"] for rec in
                   logs_page["logs"][lo:])

        # Nothing fits: the cursor is withheld entirely.
        no_room = {"logs": [{"key": f"1.0.{2 - i:02d}", "body": "z" * 5000}
                            for i in range(3)], "next": "1.0.00"}
        starved = server._bound(no_room, "logs", cursor_keys=("next",),
                                record_cursor_field="key")
        assert starved["logs"] == [] and "next" not in starved

        # The backend's LAST page carries NO cursor. A trim must still leave the
        # undisplayed records reachable: synthesize `next` from the last shown
        # record's key (the API's `before` accepts any valid key).
        last_page = {"logs": [{"key": f"1.0.{9 - i:02d}", "body": "y" * 500,
                               "time_unix_nano": i} for i in range(10)]}
        out_last = server._bound(last_page, "logs", cursor_keys=("next",),
                                 record_cursor_field="key")
        lo = out_last["logs_shown"]
        assert 0 < lo < 10
        assert out_last["next"] == f"1.0.{9 - (lo - 1):02d}"
        assert all(rec["key"] < out_last["next"] for rec in last_page["logs"][lo:])
    finally:
        server._cfg = None
        server._b = None


def test_metrics_responses_are_bounded(monkeypatch):
    """The metrics reply nests its payload (groups × time-bucket values) and was
    previously returned UNBOUNDED — a fine step over many series could return
    more than any budget allows. Trimming is honest and always bounded."""
    import fake_backend
    from nwdb_mcp import serialize

    monkeypatch.setenv("NWDB_MCP_MAX_TOKENS", "500")
    server._cfg = None
    try:
        fake = fake_backend.FakeBackend()
        server._b = fake

        def group(i: int, buckets: int) -> dict:
            return {"key": {"env": f"e{i}"}, "series": 100 + i,
                    "values": [round(j / 10, 1) for j in range(buckets)],
                    "incompatible": []}

        # Many groups: largest fitting prefix, honest note, total reported.
        fake.metrics_response = {
            "name": "cpu", "fn": "avg", "points_read": 1234,
            "groups": [group(i, 5) for i in range(200)],
        }
        out = server.tool_metrics({"name": "cpu", "fn": "avg"})
        assert serialize.estimate_tokens(out) <= 500
        assert out["truncated_to_budget"] is True
        shown = len(out["groups"])
        assert 0 < shown < 200
        assert out["groups_total"] == 200

        # One huge series: the group stays, but only the MOST RECENT buckets.
        fake.metrics_response = {
            "name": "cpu", "fn": "avg", "points_read": 20000,
            "groups": [{"key": {}, "series": 7,
                        "values": [round(j / 10, 1) for j in range(20000)],
                        "incompatible": []}],
        }
        out = server.tool_metrics({"name": "cpu", "fn": "avg"})
        assert serialize.estimate_tokens(out) <= 500
        assert out["truncated_to_budget"] is True
        assert len(out["groups"]) == 1
        vals = out["groups"][0]["values"]
        assert 0 < len(vals) < 20000
        assert vals[-1] == 1999.9  # the most recent bucket survives
        # Timestamps: kept buckets were measured at from + i*step, so the echoed
        # `from` must mark the FIRST SHOWN bucket — not the requested window
        # start, which would misrepresent when the shown measurements happened.
        step, orig_from = 60_000_000_000, 1_700_000_000_000_000_000
        fake.metrics_response = {
            "name": "cpu", "fn": "avg", "step": step, "from": orig_from,
            "points_read": 20000,
            "groups": [{"key": {}, "series": 7,
                        "values": [round(j / 10, 1) for j in range(20000)],
                        "incompatible": []}],
        }
        out = server.tool_metrics({"name": "cpu", "fn": "avg"})
        vals = out["groups"][0]["values"]
        assert 0 < len(vals) < 20000
        assert out["from"] == orig_from + (20000 - len(vals)) * step

        # A response that fits is returned untouched (same object shape).
        small = {"name": "cpu", "fn": "avg", "groups": [group(0, 3)],
                 "points_read": 3}
        fake.metrics_response = small
        assert server.tool_metrics({"name": "cpu", "fn": "avg"}) == small
    finally:
        server._cfg = None
        server._b = None


def test_list_search_tokens_are_bounded(monkeypatch):
    """Round-7: nwdb_list_traces, nwdb_search and nwdb_tokens returned the
    backend payload UNBOUNDED — a 1000-trace listing (summaries + annotations),
    a broad search, or an aggregate over many models can far exceed the budget.
    All three must trim honestly like the logs and SQL pages."""
    import fake_backend
    from nwdb_mcp import serialize

    monkeypatch.setenv("NWDB_MCP_MAX_TOKENS", "300")
    server._cfg = None
    try:
        fake = fake_backend.FakeBackend()
        server._b = fake

        # nwdb_list_traces -> {"traces": [...]}
        big_trace = {"trace_id": "t" * 32, "span_count": 7,
                     "annotations": [{"name": "common", "value": 1}]}
        fake.list_traces = lambda **kw: {"traces": [dict(big_trace) for _ in range(500)]}
        out = server.tool_list_traces({})
        assert serialize.estimate_tokens(out) <= 300
        assert out["truncated_to_budget"] is True
        assert 0 < len(out["traces"]) < 500
        assert out["traces_shown"] == len(out["traces"])
        assert out["traces_total"] == 500

        # nwdb_search -> {"spans": [...], "searched_through_lsn": N}
        big_span = {"trace_id": "t" * 32, "span_id": "s" * 16,
                    "start_ns": 1, "end_ns": 2, "name": "chat " + "z" * 60}
        fake.search = lambda q, **kw: {"spans": [dict(big_span) for _ in range(500)],
                                       "searched_through_lsn": 42}
        out = server.tool_search({"q": "chat"})
        assert serialize.estimate_tokens(out) <= 300
        assert out["truncated_to_budget"] is True
        assert 0 < len(out["spans"]) < 500
        # Non-list metadata survives the trim untouched.
        assert out["searched_through_lsn"] == 42

        # nwdb_tokens -> {"models": [...]}
        big_model = {"model": "gpt-" + "x" * 40, "count": 99,
                     "input_tokens": 123456, "output_tokens": 654321}
        fake.tokens = lambda **kw: {"models": [dict(big_model) for _ in range(500)]}
        out = server.tool_tokens({})
        assert serialize.estimate_tokens(out) <= 300
        assert out["truncated_to_budget"] is True
        assert 0 < len(out["models"]) < 500

        # A response that fits comes back untouched.
        small = {"traces": [{"trace_id": "t" * 32}]}
        fake.list_traces = lambda **kw: small
        assert server.tool_list_traces({}) == small
    finally:
        server._cfg = None
        server._b = None


def test_metrics_tail_slice_remaps_incompatible_indexes(monkeypatch):
    """`incompatible` holds bucket indexes INTO values (engine Vec<Vec<u32>>).
    Tail-slicing drops the leading buckets, so indexes below the slice start
    are gone and the rest shift — passing them through stale would misidentify
    which measurements are invalid. They must be remapped into the shown
    coordinate space (round-7 finding #1)."""
    import fake_backend
    from nwdb_mcp import serialize

    monkeypatch.setenv("NWDB_MCP_MAX_TOKENS", "500")
    server._cfg = None
    try:
        fake = fake_backend.FakeBackend()
        server._b = fake
        n = 20000
        # Mix: low indexes (will be dropped) and the two most recent buckets
        # (always shown, always remapped).
        orig_inc = [0, 5, n // 2, n - 2, n - 1]
        fake.metrics_response = {
            "name": "cpu", "fn": "avg", "step": 60_000_000_000,
            "points_read": n,
            "groups": [{"key": {}, "series": 7,
                        "values": [round(j / 10, 1) for j in range(n)],
                        "incompatible": list(orig_inc)}],
        }
        out = server.tool_metrics({"name": "cpu", "fn": "avg"})
        assert serialize.estimate_tokens(out) <= 500
        vals = out["groups"][0]["values"]
        start = n - len(vals)
        assert 0 < len(vals) < n  # a tail slice really happened
        inc = out["groups"][0]["incompatible"]
        # Exact remap: drop indexes < start, shift the rest.
        assert inc == [b - start for b in orig_inc if b >= start]
        # Every remapped index points at a shown bucket (never stale).
        assert all(isinstance(b, int) and 0 <= b < len(vals) for b in inc)
        # The most recent bucket's flag always survives with the last value.
        assert inc[-1] == len(vals) - 1
    finally:
        server._cfg = None
        server._b = None


def test_get_trace_max_tokens_is_capped_by_server_config(monkeypatch):
    """Round-9: NWDB_MCP_MAX_TOKENS is the SERVER-ENFORCED ceiling, but
    tool_get_trace let the caller's `max_tokens` argument override it — a 200-
    token configuration came back at 5,107 estimated tokens when the caller
    asked for more. A smaller budget is honored; a larger one is clamped."""
    import fake_backend
    from nwdb_mcp import serialize

    monkeypatch.setenv("NWDB_MCP_MAX_TOKENS", "200")
    server._cfg = None
    try:
        fake = fake_backend.FakeBackend()
        server._b = fake
        fake.add_trace("t" * 32, [
            {"span_id": f"s{i}", "service_name": "svc", "name": "op",
             "start_ns": i, "end_ns": i + 1,
             "attributes": {"gen_ai.input.messages": "z" * 2000}}
            for i in range(10)])

        # Caller asks for 100,000 tokens against a 200-token config: clamped.
        out = server.tool_get_trace({"trace_id": "t" * 32, "max_tokens": 100000})
        assert serialize.estimate_tokens(out) < 1000, (
            f"configured cap overridden: {serialize.estimate_tokens(out)} tokens")

        # Caller asks for a SMALLER budget: honored (output stays under it).
        out = server.tool_get_trace({"trace_id": "t" * 32, "max_tokens": 60})
        assert serialize.estimate_tokens(out) < 400

        # No argument: the configured budget applies.
        out = server.tool_get_trace({"trace_id": "t" * 32})
        assert serialize.estimate_tokens(out) < 1000
    finally:
        server._cfg = None
        server._b = None


def test_metrics_pathological_budget_raises_is_error(monkeypatch):
    """When not even one bucket fits, the failure must be a FAILURE: the handler
    raises so the dispatcher reports isError=True — an {"error": ...} dict would
    ride back as a successful tool call (isError=False), never an oversized
    payload, and never a crash-less silent success."""
    import fake_backend

    monkeypatch.setenv("NWDB_MCP_MAX_TOKENS", "50")
    server._cfg = None
    try:
        fake = fake_backend.FakeBackend()
        server._b = fake
        fake.metrics_response = {
            "name": "cpu", "fn": "avg", "points_read": 999,
            "groups": [{"key": {}, "series": 1,
                        "values": [float(i) for i in range(50000)],
                        "incompatible": []}],
        }
        with pytest.raises(RuntimeError, match="exceeds the"):
            server.tool_metrics({"name": "cpu", "fn": "avg"})
    finally:
        server._cfg = None
        server._b = None


# ---- finding #3: metrics q and attr filters must reach the backend ---------------------

def test_metrics_forwards_q_and_attr_filters():
    """fn=quantile needs `q`, and the schema's object-valued `attr` must both
    reach the backend — previously q was dropped entirely and attr filters were
    silently discarded because only flat `attr.<k>` keys were read."""
    import fake_backend

    fake = fake_backend.FakeBackend()
    server._b = fake
    try:
        server.tool_metrics({"name": "latency", "fn": "quantile", "q": 0.95,
                             "attr": {"http.method": "GET", "env": "prod"},
                             "step": 60000000000})
        _, kwargs = fake.received[-1]
        assert kwargs["q"] == 0.95
        assert kwargs["attributes"] == {"http.method": "GET", "env": "prod"}
        assert kwargs["step"] == 60000000000

        # Flat `attr.<k>` keys still work, and both forms merge.
        server.tool_metrics({"name": "latency", "fn": "avg",
                             "attr.region": "eu", "attr": {"env": "prod"}})
        _, kwargs = fake.received[-1]
        assert kwargs["attributes"] == {"region": "eu", "env": "prod"}

        # No filters at all: nothing invented.
        server.tool_metrics({"name": "latency", "fn": "avg"})
        _, kwargs = fake.received[-1]
        assert kwargs["attributes"] == {}
        assert kwargs["q"] is None
    finally:
        server._b = None


def test_metrics_rejects_non_scalar_attr_values():
    """A nested attr value is an error, not a silently stringified guess."""
    import fake_backend

    fake = fake_backend.FakeBackend()
    server._b = fake
    try:
        with pytest.raises(ValueError):
            server.tool_metrics({"name": "m", "fn": "avg",
                                 "attr": {"bad": {"nested": 1}}})
        assert fake.received == []
    finally:
        server._b = None
