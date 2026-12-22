"""A fake of the nwdb HTTP surface that mirrors the REAL contract (verified
against the Rust source), so tests catch contract drift, not my assumptions.

The fake's request handling and response envelopes match what the server actually
does: params are read by name, the response is {"traces":[...]}, the logs
endpoint returns `next` (the last record's key), etc.
"""
from __future__ import annotations

from typing import Any, Optional


class FakeBackend:
    """A fake Backend with the same interface as backend.Backend.

    Records the requests it receives so tests can assert the exact params sent.
    """

    def __init__(self) -> None:
        self.traces: dict[str, dict[str, Any]] = {}
        self.annotations: list[dict[str, Any]] = []
        self.sql_results: dict[str, dict[str, Any]] = {}
        self.received: list[tuple[str, dict[str, Any]]] = []
        # Tests can inject an arbitrary metrics reply (e.g. an oversized one).
        self.metrics_response: Optional[dict[str, Any]] = None

    def add_trace(self, trace_id: str, spans: list[dict[str, Any]]) -> None:
        self.traces[trace_id] = {"trace_id": trace_id, "spans": spans}

    # ---- HTTP surface (mirrors the real contract) ----
    def health(self) -> dict[str, Any]:
        return {"status": 200, "body": "ok"}

    def stats(self) -> dict[str, Any]:
        return {"parts": len(self.traces), "records_ingested": sum(len(t.get("spans", [])) for t in self.traces.values())}

    def list_traces(self, **kwargs) -> dict[str, Any]:
        self.received.append(("list_traces", kwargs))
        out = []
        for t in self.traces.values():
            if kwargs.get("service") and kwargs["service"] not in _services(t):
                continue
            if kwargs.get("model") and kwargs["model"] not in _models(t):
                continue
            if kwargs.get("error") is not None and bool(t.get("error")) != kwargs["error"]:
                continue
            out.append(t)
            if len(out) >= kwargs.get("limit", 20):
                break
        return {"traces": out}

    def get_trace(self, trace_id: str) -> dict[str, Any]:
        self.received.append(("get_trace", {"trace_id": trace_id}))
        return self.traces.get(trace_id, {"error": "not found"})

    def get_trace_protobuf(self, trace_id: str) -> bytes:
        return b""

    def search(self, q: str, **kwargs) -> dict[str, Any]:
        self.received.append(("search", {"q": q, **kwargs}))
        hits = []
        for t in self.traces.values():
            for s in t.get("spans", []):
                if q.lower() in _span_body(s).lower():
                    hits.append({"trace_id": t["trace_id"], "span": s})
                    if len(hits) >= kwargs.get("limit", 20):
                        return {"spans": hits, "searched_through_lsn": 0}
        return {"spans": hits, "searched_through_lsn": 0}

    def logs(self, q: Optional[str] = None, **kwargs) -> dict[str, Any]:
        self.received.append(("logs", {"q": q, **kwargs}))
        # Real shape (verified against the API): a page of records, each with a
        # `key`, plus `next` — the key of the LAST record returned, which the
        # caller passes as `before` for the next page.
        return {"logs": [], "next": None}

    def metrics(self, name: str, fn: str, **kwargs) -> dict[str, Any]:
        self.received.append(("metrics", {"name": name, "fn": fn, **kwargs}))
        if self.metrics_response is not None:
            return self.metrics_response
        # Real shape (verified against api_metrics.rs): groups of
        # {key, series, values[], incompatible[]} per `by` combination.
        return {"name": name, "fn": fn, "groups": [], "points_read": 0}

    def tokens(self, **kwargs) -> dict[str, Any]:
        self.received.append(("tokens", kwargs))
        return {"models": []}

    # ---- write path ----
    def annotate(self, trace_id: str, span_id: Optional[str] = None,
                 name: str = "common", source: Optional[str] = None,
                 time_ns: Optional[int] = None, value: Optional[float] = None,
                 label: Optional[str] = None, comment: Optional[str] = None,
                 delete: Optional[bool] = None) -> dict[str, Any]:
        self.received.append(("annotate", {"trace_id": trace_id, "span_id": span_id,
                                           "name": name, "value": value, "comment": comment}))
        self.annotations.append({"trace_id": trace_id, "span_id": span_id,
                                 "name": name, "value": value, "comment": comment})
        return {"ok": True}

    # ---- SQL ----
    def sql(self, query: str) -> dict[str, Any]:
        self.received.append(("sql", {"query": query}))
        return self.sql_results.get(query, {"columns": [], "rows": []})


def _span_body(span: dict[str, Any]) -> str:
    attrs = span.get("attributes") or {}
    for key in ("gen_ai.input.messages", "gen_ai.output.messages",
                "gen_ai.system_instructions", "gen_ai.tool.call.result",
                "gen_ai.prompt", "gen_ai.completion"):
        v = attrs.get(key)
        if isinstance(v, str) and v:
            return v
    return ""


def _services(trace: dict[str, Any]) -> list[str]:
    return [s.get("service_name", "") for s in trace.get("spans", [])]


def _models(trace: dict[str, Any]) -> list[str]:
    models = set()
    for s in trace.get("spans", []):
        for attr in ("gen_ai.request.model", "gen_ai.response.model"):
            v = (s.get("attributes") or {}).get(attr)
            if isinstance(v, str):
                models.add(v)
    return list(models)
