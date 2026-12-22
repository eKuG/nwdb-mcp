"""Tests that the contracts module builds the exact params the real server expects.

These verify the request shapes against the Rust source (verified), so a contract
drift fails the test.
"""
import pytest
from nwdb_mcp import contracts


def test_traces_list_params():
    """GET /api/v1/traces: the server reads these exact names."""
    p = contracts.traces_list_params(from_ns=100, to_ns=200, service="svc",
                                     model="example-model", error=True, limit=50)
    assert p["from"] == 100
    assert p["to"] == 200
    assert p["service"] == "svc"
    assert p["model"] == "example-model"
    assert p["error"] == "true"
    assert p["limit"] == 50


def test_traces_list_params_omits_unset():
    """Unset params are omitted from the request (not sent as null)."""
    p = contracts.traces_list_params()
    assert "from" not in p
    assert "service" not in p
    assert p["limit"] == contracts.DEFAULT_LIMIT


def test_search_params():
    """GET /api/v1/search: `q` is required."""
    p = contracts.search_params(q="find me", from_ns=100, to_ns=200, limit=30)
    assert p["q"] == "find me"
    assert p["from"] == 100
    assert p["to"] == 200
    assert p["limit"] == 30


def test_logs_params():
    """GET /api/v1/logs: `before` is the pagination cursor."""
    p = contracts.logs_params(q="test", severity_min="error", before="123.456.7", limit=10)
    assert p["q"] == "test"
    assert p["severity_min"] == "error"
    assert p["before"] == "123.456.7"
    assert p["limit"] == 10


def test_metrics_query_params():
    """GET /api/v1/metrics/query, `name` and `fn` are required. `step` is an
    integer of nanoseconds (the server parses it with p.int("step")); a string
    like "5m" would be rejected, so the test uses the integer form."""
    p = contracts.metrics_query_params(name="cpu.usage", fn="rate", from_ns=100,
                                       to_ns=200, step=5 * 60 * 1_000_000_000,
                                       by=["host"], attributes={"env": "prod"})
    assert p["name"] == "cpu.usage"
    assert p["fn"] == "rate"
    assert p["from"] == 100
    assert p["to"] == 200
    assert p["step"] == 300 * 1_000_000_000
    assert p["by"] == "host"
    assert p["attr.env"] == "prod"


def test_metrics_query_params_rejects_unknown_fn():
    """An unknown `fn` raises (the server would reject it too)."""
    with pytest.raises(ValueError):
        contracts.metrics_query_params(name="m", fn="unknown_fn")


def test_metrics_semconv_uses_on_off():
    """The server parses `semconv` as on/off ONLY: any other value answers 400
    "`semconv` must be on or off" (api_metrics.rs). true/false would kill every
    call that sets it."""
    assert contracts.metrics_query_params(name="m", fn="last", semconv=True)["semconv"] == "on"
    assert contracts.metrics_query_params(name="m", fn="last", semconv=False)["semconv"] == "off"
    assert "semconv" not in contracts.metrics_query_params(name="m", fn="last")


def test_tokens_params():
    """GET /api/v1/tokens: `operation` is the only filter (no model)."""
    p = contracts.tokens_params(from_ns=100, to_ns=200, operation="generate")
    assert p["from"] == 100
    assert p["to"] == 200
    assert p["operation"] == "generate"
    # The server does not accept a `model` parameter.
    assert "model" not in p


def test_annotations_request():
    """POST /api/v1/annotations: each item has a per-item `trace_id` and `comment`."""
    body = contracts.annotations_request([
        {"trace_id": "abc", "name": "common", "value": 5, "comment": "great"},
    ])
    assert "annotations" in body
    assert len(body["annotations"]) == 1
    item = body["annotations"][0]
    assert item["trace_id"] == "abc"
    assert item["comment"] == "great"
    # The field is `comment`, not `body`.
    assert "body" not in item


def test_annotations_passes_delete_through():
    """The server's Item has a `delete` boolean (annotate.rs); stripping it made
    annotation deletion impossible. Set values ride, unset fields are omitted."""
    body = contracts.annotations_request([
        {"trace_id": "abc", "name": "common", "delete": True},
    ])
    assert body["annotations"][0]["delete"] is True
    body = contracts.annotations_request([
        {"trace_id": "abc", "name": "common", "delete": None, "value": None},
    ])
    assert "delete" not in body["annotations"][0]
    assert "value" not in body["annotations"][0]


def test_result_parsing():
    """The parsers read the shapes the server ACTUALLY sends (verified against
    the Rust source): logs paginate with `next`, a metrics query answers with
    `groups`."""
    # Traces
    data = {"traces": [{"trace_id": "abc", "span_count": 2}]}
    assert len(contracts.traces_result(data)) == 1
    # Logs: api.rs list_logs writes "next" as the cursor field.
    data = {"logs": [{"time_unix_nano": 123}], "next": "b" * 32}
    logs, cursor = contracts.logs_result(data)
    assert len(logs) == 1
    assert cursor == "b" * 32
    # A full page has no `next`; the cursor is None, not a missing key error.
    logs, cursor = contracts.logs_result({"logs": []})
    assert (logs, cursor) == ([], None)
    # Metrics: api_metrics.rs render_query writes {"name":..., "groups":[...]}.
    data = {"name": "cpu.usage", "kind": "sum", "groups": [
        {"key": {"host": "h1"}, "values": [{"t": 1}], "incompatible": []}]}
    assert len(contracts.metrics_result(data)) == 1
    # Tokens
    data = {"models": [{"model": "example-model", "count": 100}]}
    assert len(contracts.tokens_result(data)) == 1
    # Search
    data = {"spans": [{"trace_id": "abc"}], "searched_through_lsn": 1}
    assert len(contracts.search_result(data)) == 1
