"""The data plane: a typed client over nwdb's HTTP query API and PG wire door.

Every request shape is built by `contracts.py` (verified against the Rust source),
so this module cannot drift from the server's actual API. Read-only except
annotations.
"""
from __future__ import annotations

from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from . import contracts


class Backend:
    """A connected (or connectable) nightswatchDB instance."""

    def __init__(self, api_url: str, pg_dsn: str, timeout: float = 30.0) -> None:
        self.api_url = api_url.rstrip("/")
        self.pg_dsn = pg_dsn
        self._timeout = timeout
        self._http: Optional[httpx.Client] = None

    def client(self) -> httpx.Client:
        if self._http is None:
            # The API's Host check is always on; localhost is always allowed.
            self._http = httpx.Client(base_url=self.api_url, timeout=self._timeout)
        return self._http

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    # ---- health / stats -------------------------------------------------

    def health(self) -> dict[str, Any]:
        # A non-2xx health response is a failure, not a success: raise so the
        # caller (and the agent) sees it, rather than reporting ok: true for a
        # 503.
        r = self.client().get("/healthz")
        r.raise_for_status()
        return {"status": r.status_code, "body": r.text}

    def stats(self) -> dict[str, Any]:
        return self._get("/api/v1/stats")

    # ---- typed query tools -------------------------------------------------

    def list_traces(
        self,
        from_ns: Optional[int] = None,
        to_ns: Optional[int] = None,
        service: Optional[str] = None,
        model: Optional[str] = None,
        error: Optional[bool] = None,
        limit: int = contracts.DEFAULT_LIMIT,
        annotation: Optional[str] = None,
        annotation_source: Optional[str] = None,
        annotation_min: Optional[float] = None,
        annotation_max: Optional[float] = None,
        annotation_label: Optional[str] = None,
    ) -> dict[str, Any]:
        """GET /api/v1/traces — returns `{"traces":[...summary...], ...}`."""
        return self._get("/api/v1/traces", contracts.traces_list_params(
            from_ns, to_ns, service, model, error, limit,
            annotation, annotation_source, annotation_min, annotation_max, annotation_label))

    def get_trace(self, trace_id: str) -> dict[str, Any]:
        """GET /api/v1/traces/{id} — returns the full trace (spans + annotations)."""
        return self._get(f"/api/v1/traces/{trace_id}")

    def get_trace_protobuf(self, trace_id: str) -> bytes:
        """The protobuf form of a trace (ACCEPT: application/x-protobuf)."""
        r = self.client().get(
            f"/api/v1/traces/{trace_id}",
            headers={"ACCEPT": "application/x-protobuf"},
        )
        r.raise_for_status()
        return r.content

    def search(self, q: str, from_ns: Optional[int] = None, to_ns: Optional[int] = None,
               limit: int = contracts.DEFAULT_LIMIT) -> dict[str, Any]:
        """GET /api/v1/search — returns `{"spans":[...], "searched_through_lsn":N}`."""
        return self._get("/api/v1/search", contracts.search_params(q, from_ns, to_ns, limit))

    def logs(self, q: Optional[str] = None, from_ns: Optional[int] = None,
             to_ns: Optional[int] = None, severity_min: Optional[str] = None,
             trace_id: Optional[str] = None, before: Optional[str] = None,
             limit: int = contracts.DEFAULT_LIMIT, service: Optional[str] = None) -> dict[str, Any]:
        """GET /api/v1/logs — a page of `logs` plus `next`, the KEY of the last
        record returned (pass it as `before` for the next page; the API keeps
        only records strictly below it)."""
        return self._get("/api/v1/logs", contracts.logs_params(
            q, from_ns, to_ns, severity_min, trace_id, before, limit, service))

    def metrics(self, name: str, fn: str, from_ns: Optional[int] = None,
                to_ns: Optional[int] = None, step: Optional[int] = None,
                q: Optional[float] = None, unit: Optional[str] = None,
                kind: Optional[str] = None, monotonic: Optional[bool] = None,
                by: Optional[list[str]] = None,
                attributes: Optional[dict[str, str]] = None,
                semconv: Optional[bool] = None) -> dict[str, Any]:
        """GET /api/v1/metrics/query — `name` and `fn` are required."""
        return self._get("/api/v1/metrics/query", contracts.metrics_query_params(
            name, fn, from_ns, to_ns, step, q, unit, kind, monotonic, by, attributes, semconv))

    def tokens(self, from_ns: Optional[int] = None, to_ns: Optional[int] = None,
               operation: Optional[str] = None,
               limit: int = contracts.TOKENS_DEFAULT_LIMIT) -> dict[str, Any]:
        """GET /api/v1/tokens — token totals per operation (no model filter)."""
        return self._get("/api/v1/tokens", contracts.tokens_params(from_ns, to_ns, operation, limit))

    # ---- write path --------------------------------------------------------

    def annotate(self, trace_id: str, span_id: Optional[str] = None,
                 name: str = "common", source: Optional[str] = None,
                 time_ns: Optional[int] = None, value: Optional[float] = None,
                 label: Optional[str] = None, comment: Optional[str] = None,
                 delete: Optional[bool] = None) -> dict[str, Any]:
        """POST /api/v1/annotations — each item has a per-item `trace_id` and a
        `comment` field (the server's Item struct, verified)."""
        item = {
            "trace_id": trace_id,
            "span_id": span_id,
            "name": name,
            "source": source,
            "time_ns": time_ns,
            "value": value,
            "label": label,
            "comment": comment,
            "delete": delete,
        }
        body = contracts.annotations_request([item])
        result = self._post("/api/v1/annotations", body)
        # nwdb ALWAYS answers HTTP 200 for this endpoint; the per-item outcome is
        # in the body: {"accepted": N, "rejected": [{"index": i, "error": "..."}]}.
        # Checking only the status code would report a rejected annotation as a
        # success — a write that never happened, presented as done. So the body is
        # inspected: any rejection raises, and the dispatcher turns that into
        # is_error for the agent.
        rejected = result.get("rejected") if isinstance(result, dict) else None
        if rejected:
            errors = "; ".join(
                str(r.get("error", "unknown error")) if isinstance(r, dict) else str(r)
                for r in rejected
            )
            raise RuntimeError("nwdb rejected the annotation: " + errors)
        return result

    # ---- SQL escape hatch --------------------------------------------------

    def sql(self, query: str) -> dict[str, Any]:
        """Run read-only SQL over the PG wire (pg8000). The tool layer never
        imports a driver directly; it goes through here."""
        from . import pg
        return pg.run(self.pg_dsn, query)

    # ---- internals ---------------------------------------------------------

    def _get(self, path: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        r = self.client().get(path, params=params or {})
        r.raise_for_status()
        return r.json()

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        r = self.client().post(path, json=body)
        r.raise_for_status()
        return r.json()
