"""Tests for the backend's HTTP semantics that the status code alone cannot show.

The annotations endpoint ALWAYS answers HTTP 200; the per-item outcome lives in
the response body (`{"accepted": N, "rejected": [{"index": i, "error": "..."}]}`,
verified against upstream crates/server/src/api/annotate.rs). A rejected write
must surface as an error, never as a success.

On the other end, a non-2xx answer must QUOTE the server's reason: nwdb sends
failures as JSON `{"error": "..."}` and a bare "400 Bad Request" tells the
agent nothing about what to change (round-12 #10).
"""
import httpx
import pytest

from nwdb_mcp import backend as backend_mod
from nwdb_mcp.backend import Backend


def _response(status: int, *, json_body=None, text_body: str = "") -> httpx.Response:
    kwargs = {}
    if json_body is not None:
        kwargs["json"] = json_body
    elif text_body:
        kwargs["text"] = text_body
    return httpx.Response(status, request=httpx.Request("GET", "http://test/"), **kwargs)


def _backend_returning(monkeypatch, response):
    """A Backend whose POST returns `response` (no network)."""
    b = Backend(api_url="http://127.0.0.1:1", pg_dsn="postgresql://x/y")
    monkeypatch.setattr(b, "_post", lambda path, body: response)
    return b


def test_annotate_raises_when_the_item_is_rejected(monkeypatch):
    """HTTP 200 with a rejected item is a FAILURE: the write never happened."""
    b = _backend_returning(monkeypatch, {
        "accepted": 0,
        "rejected": [{"index": 0, "error": "trace not found"}],
    })
    with pytest.raises(RuntimeError, match="trace not found"):
        b.annotate("no-such-trace")


def test_annotate_returns_the_result_when_accepted(monkeypatch):
    b = _backend_returning(monkeypatch, {"accepted": 1, "rejected": []})
    assert b.annotate("t1", comment="good")["accepted"] == 1


def test_annotate_rejection_error_text_is_reported(monkeypatch):
    """The agent sees WHY the annotation was rejected, not just that it was."""
    b = _backend_returning(monkeypatch, {
        "accepted": 0,
        "rejected": [{"index": 0, "error": "value out of range"}],
    })
    with pytest.raises(RuntimeError) as exc:
        b.annotate("t1", value=99.0)
    assert "value out of range" in str(exc.value)


def test_annotate_malformed_body_is_passed_through(monkeypatch):
    """A body without the rejected field (a future API change) is not mistaken
    for success/failure: it is returned as-is."""
    b = _backend_returning(monkeypatch, {"ok": True})
    assert b.annotate("t1") == {"ok": True}


# ---- round-12 #7: the trace id must never reach the URL raw -----------------------

def test_get_trace_rejects_path_traversal_before_any_request(monkeypatch):
    """`../stats` used to be interpolated raw into the path, and httpx
    normalizes dot segments client-side, so a "trace" lookup could land on
    another route entirely. The id must be rejected locally, with no request."""
    b = Backend(api_url="http://127.0.0.1:1", pg_dsn="postgresql://x/y")

    def _no_network(*args, **kwargs):
        raise AssertionError("no HTTP request may be made for an invalid trace id")

    monkeypatch.setattr(b, "_get", _no_network)
    for bad in ("../stats", "x?foo=1", "x#frag", "..%2Fstats", "None", "",
                "a" * 31, "z" * 32, None, 123):
        with pytest.raises(ValueError, match="32 hex digits"):
            b.get_trace(bad)


def test_get_trace_accepts_a_well_formed_id(monkeypatch):
    """The guard admits exactly what the API parses: 32 hex digits."""
    b = Backend(api_url="http://127.0.0.1:1", pg_dsn="postgresql://x/y")
    seen = {}

    def _fake_get(path):
        seen["path"] = path
        return {"trace_id": "a" * 32}

    monkeypatch.setattr(b, "_get", _fake_get)
    tid = "abcdef0123456789abcdef0123456789"
    assert b.get_trace(tid) == {"trace_id": "a" * 32}


# ---- round-12 #10: an error response must say WHY --------------------------------

def _fake_client(responses):
    """A fake httpx client whose requests all answer with `responses` (one per
    call order); supports both .get() and the streaming .stream() context the
    backend reads through."""
    calls = []

    class _Ctx:
        def __init__(self, r):
            self._r = r

        def __enter__(self):
            return self._r

        def __exit__(self, *exc):
            return False

    class _FakeClient:
        def get(self, path, params=None):
            calls.append(path)
            return responses.pop(0)

        def stream(self, method, path, params=None):
            calls.append(path)
            return _Ctx(responses.pop(0))

    _FakeClient.calls = calls
    return _FakeClient()


def test_error_body_is_quoted_in_the_raised_message():
    r = _response(400, json_body={"error": "limit must be a positive integer"})
    with pytest.raises(RuntimeError) as exc:
        backend_mod._raise_for_status(r)
    msg = str(exc.value)
    assert "400" in msg
    assert "limit must be a positive integer" in msg


def test_non_json_error_body_is_quoted(monkeypatch):
    r = _response(502, text_body="<html>" + "x" * 900)
    with pytest.raises(RuntimeError) as exc:
        backend_mod._raise_for_status(r)
    msg = str(exc.value)
    assert "502" in msg
    assert "<html>" in msg


def test_oversized_error_body_is_marked_truncated(monkeypatch):
    monkeypatch.setattr(backend_mod, "_ERROR_BODY_BYTES", 100)
    r = _response(502, text_body="y" * 5000)
    with pytest.raises(RuntimeError) as exc:
        backend_mod._raise_for_status(r)
    assert "... (truncated)" in str(exc.value)


def test_success_response_passes_through():
    backend_mod._raise_for_status(_response(200, json_body={"ok": 1}))
    backend_mod._raise_for_status(_response(204))


def test_backend_get_surfaces_the_error_reason(monkeypatch):
    """End to end through _get: agent-facing failure text includes the server's
    reason, not just a bare status line."""
    b = Backend(api_url="http://127.0.0.1:1", pg_dsn="postgresql://x/y")
    monkeypatch.setattr(
        b, "_http", _fake_client([_response(400, json_body={"error": "unknown parameter: foo"})]))
    with pytest.raises(RuntimeError) as exc:
        b.stats()
    assert "unknown parameter: foo" in str(exc.value)


# ---- round-12 #9: the read itself is bounded ----------------------------------------

def test_get_parses_the_streamed_body(monkeypatch):
    b = Backend(api_url="http://127.0.0.1:1", pg_dsn="postgresql://x/y")
    monkeypatch.setattr(b, "_http", _fake_client([_response(200, json_body={"n": 7})]))
    assert b.stats() == {"n": 7}


def test_oversized_response_aborts_the_read(monkeypatch):
    """The token budget trims what is SENT, but the read comes first: a body past
    the bound must abort with an actionable error, not buffer without limit."""
    monkeypatch.setattr(backend_mod, "_MAX_RESPONSE_BYTES", 100)
    b = Backend(api_url="http://127.0.0.1:1", pg_dsn="postgresql://x/y")
    monkeypatch.setattr(
        b, "_http", _fake_client([_response(200, text_body="z" * 5000)]))
    with pytest.raises(RuntimeError, match="read bound"):
        b.stats()


# ---- round-12 #20: a DOWN database fails loudly, never fakes success ------------

def test_api_down_raises_a_connect_error():
    """No server on the port: every read raises httpx.ConnectError. The
    dispatcher turns that into is_error with the message; what must NEVER happen
    is a success-shaped answer for an unreachable database."""
    b = Backend(api_url="http://127.0.0.1:1", pg_dsn="postgresql://x/y")
    for call in (lambda: b.health(), lambda: b.stats(),
                 lambda: b.list_traces(), lambda: b.logs()):
        with pytest.raises(httpx.ConnectError):
            call()
    b.close()