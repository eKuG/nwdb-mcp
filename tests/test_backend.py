"""Tests for the backend's HTTP semantics that the status code alone cannot show.

The annotations endpoint ALWAYS answers HTTP 200; the per-item outcome lives in
the response body (`{"accepted": N, "rejected": [{"index": i, "error": "..."}]}`,
verified against upstream crates/server/src/api/annotate.rs). A rejected write
must surface as an error, never as a success.
"""
import pytest

from nwdb_mcp.backend import Backend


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
    for success/failure — it is returned as-is."""
    b = _backend_returning(monkeypatch, {"ok": True})
    assert b.annotate("t1") == {"ok": True}