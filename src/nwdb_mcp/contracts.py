"""The single source of truth for the NightsWatchDB HTTP/SQL contracts.

Every request shape and response shape the server emits or parses is defined
here, verified against the Rust source (crates/server/src/api.rs,
api_metrics.rs, api/annotate.rs). backend.py and digest.py import from here so
they cannot drift apart.

All timestamps are nanoseconds since the Unix epoch unless noted. `from`/`to`
default to a one-hour window ending now (the server's HOUR_NS).
"""
from __future__ import annotations

from typing import Any, Optional

# ---- the server's own defaults (mirrored from the Rust source) ----------------

HOUR_NS = 3_600_000_000_000
DEFAULT_LIMIT = 20
MAX_LIMIT = 1000
TOKENS_DEFAULT_LIMIT = 1000
TOKENS_MAX_LIMIT = 10_000
LOGS_PAGE_BYTES = 4 << 20  # 4 MiB: a page is at most this plus one record

# ---- metric functions (the `fn` parameter) ------------------------------------

METRIC_FNS = ("last", "min", "max", "avg", "sum", "count", "increase", "rate", "quantile")
METRIC_KINDS = ("gauge", "sum", "histogram", "exponential_histogram", "summary")


# ---- request builders ---------------------------------------------------------

def traces_list_params(
    from_ns: Optional[int] = None,
    to_ns: Optional[int] = None,
    service: Optional[str] = None,
    model: Optional[str] = None,
    error: Optional[bool] = None,
    limit: int = DEFAULT_LIMIT,
    annotation: Optional[str] = None,
    annotation_source: Optional[str] = None,
    annotation_min: Optional[float] = None,
    annotation_max: Optional[float] = None,
    annotation_label: Optional[str] = None,
) -> dict[str, Any]:
    """GET /api/v1/traces: the server reads these exact names (verified)."""
    p: dict[str, Any] = {}
    if from_ns is not None:
        p["from"] = from_ns
    if to_ns is not None:
        p["to"] = to_ns
    if service:
        p["service"] = service
    if model:
        p["model"] = model
    if error is not None:
        p["error"] = "true" if error else "false"
    if annotation:
        p["annotation"] = annotation
    if annotation_source:
        p["annotation_source"] = annotation_source
    if annotation_min is not None:
        p["annotation_min"] = annotation_min
    if annotation_max is not None:
        p["annotation_max"] = annotation_max
    if annotation_label:
        p["annotation_label"] = annotation_label
    p["limit"] = _clamp(limit, DEFAULT_LIMIT, MAX_LIMIT)
    return p


def search_params(q: str, from_ns: Optional[int] = None, to_ns: Optional[int] = None,
                  limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """GET /api/v1/search: `q` is required."""
    p: dict[str, Any] = {"q": q, "limit": _clamp(limit, DEFAULT_LIMIT, MAX_LIMIT)}
    if from_ns is not None:
        p["from"] = from_ns
    if to_ns is not None:
        p["to"] = to_ns
    return p


def logs_params(q: Optional[str] = None, from_ns: Optional[int] = None,
                to_ns: Optional[int] = None, severity_min: Optional[str] = None,
                trace_id: Optional[str] = None, before: Optional[str] = None,
                limit: int = DEFAULT_LIMIT, service: Optional[str] = None) -> dict[str, Any]:
    """GET /api/v1/logs, `before` is the pagination cursor (a `<time_ns>.<arrival>.<seq>`
    string the server returns in the `next` field)."""
    p: dict[str, Any] = {"limit": _clamp(limit, DEFAULT_LIMIT, MAX_LIMIT)}
    if q:
        p["q"] = q
    if from_ns is not None:
        p["from"] = from_ns
    if to_ns is not None:
        p["to"] = to_ns
    if severity_min:
        p["severity_min"] = severity_min
    if trace_id:
        p["trace_id"] = trace_id
    if before:
        p["before"] = before
    if service:
        p["service"] = service
    return p


def metrics_query_params(name: str, fn: str, from_ns: Optional[int] = None,
                         to_ns: Optional[int] = None, step: Optional[int] = None,
                         q: Optional[float] = None, unit: Optional[str] = None,
                         kind: Optional[str] = None, monotonic: Optional[bool] = None,
                         by: Optional[list[str]] = None,
                         attributes: Optional[dict[str, str]] = None,
                         semconv: Optional[bool] = None) -> dict[str, Any]:
    """GET /api/v1/metrics/query: `name` and `fn` are required.

    `step` is an integer number of nanoseconds (the server parses it with
    `p.int("step")`; a string like "5m" is rejected). `q` is the quantile in
    [0, 1], required when `fn=quantile`. `by` is a comma-separated list of
    attribute keys to group by. Attribute filters are `attr.<key>=<value>`.
    """
    if fn not in METRIC_FNS:
        raise ValueError(f"fn must be one of {METRIC_FNS}")
    if fn == "quantile" and q is None:
        raise ValueError("`q` is required with `fn=quantile`")
    if q is not None and not (0.0 <= q <= 1.0):
        raise ValueError("`q` must be in [0, 1]")
    p: dict[str, Any] = {"name": name, "fn": fn}
    if from_ns is not None:
        p["from"] = from_ns
    if to_ns is not None:
        p["to"] = to_ns
    if step is not None:
        p["step"] = step
    if q is not None:
        p["q"] = q
    if unit:
        p["unit"] = unit
    if kind:
        p["kind"] = kind
    if monotonic is not None:
        p["monotonic"] = "true" if monotonic else "false"
    if by:
        p["by"] = ",".join(by)
    if semconv is not None:
        # The server takes ONLY on/off (api_metrics.rs: any other value is a 400
        # "`semconv` must be on or off"); true/false was rejected.
        p["semconv"] = "on" if semconv else "off"
    if attributes:
        for k, v in attributes.items():
            p[f"attr.{k}"] = v
    return p


def tokens_params(from_ns: Optional[int] = None, to_ns: Optional[int] = None,
                  operation: Optional[str] = None,
                  limit: int = TOKENS_DEFAULT_LIMIT) -> dict[str, Any]:
    """GET /api/v1/tokens, `operation` is the only filter (the server does not
    accept a `model` parameter; token totals are grouped per MODEL)."""
    p: dict[str, Any] = {"limit": _clamp(limit, 1, TOKENS_MAX_LIMIT)}
    if from_ns is not None:
        p["from"] = from_ns
    if to_ns is not None:
        p["to"] = to_ns
    if operation:
        p["operation"] = operation
    return p


def annotations_request(items: list[dict[str, Any]]) -> dict[str, Any]:
    """POST /api/v1/annotations: the body is `{"annotations": [Item ...]}`, and
    each Item has per-item `trace_id` (the server's Req/Item structs, verified).

    Each item: trace_id, span_id?, name, source?, time_ns?, value?, label?,
    comment?, delete? (the server's Item struct has all of these, `delete`
    included and read as a boolean; unset fields are omitted). (`comment` is
    the field name, not `body`.)
    """
    out: list[dict[str, Any]] = []
    for it in items:
        item = {k: v for k, v in it.items() if v is not None}
        out.append(item)
    return {"annotations": out}


# ---- response parsing ----------------------------------------------------------

def traces_result(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The list endpoint returns `{"traces":[{...summary...}], ...}`."""
    return data.get("traces", [])


def trace_summary(trace: dict[str, Any]) -> dict[str, Any]:
    """A summary line as the list endpoint returns it."""
    return {
        "trace_id": trace.get("trace_id"),
        "root_service": trace.get("root_service"),
        "root_name": trace.get("root_name"),
        "start_ns": trace.get("start_ns"),
        "end_ns": trace.get("end_ns"),
        "span_count": trace.get("span_count"),
        "error": trace.get("error"),
        "input_tokens": trace.get("input_tokens"),
        "output_tokens": trace.get("output_tokens"),
        "models": trace.get("models"),
    }


def search_result(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The search endpoint returns `{"spans":[...], "searched_through_lsn":N}`."""
    return data.get("spans", [])


def logs_result(data: dict[str, Any]) -> tuple[list[dict[str, Any]], Optional[str]]:
    """The logs endpoint returns a page plus `next` when truncated (verified in
    api.rs list_logs: the cursor rides in the `next` field)."""
    return data.get("logs", []), data.get("next")


def metrics_result(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The metrics query endpoint returns `{"name":..., "groups":[...]}` (verified
    in api_metrics.rs render_query): one group per `by` combination, each with
    `key`, a `values` array per time bucket, and `incompatible` bucket indexes."""
    return data.get("groups", [])


def tokens_result(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The tokens endpoint returns `{"models":[{model, count, ...}]}` (a list of
    per-model rows, sorted by count)."""
    return data.get("models", [])


def annotate_result(data: dict[str, Any]) -> dict[str, Any]:
    """The annotations endpoint returns what was written."""
    return data


# ---- helpers -------------------------------------------------------------------------

def _clamp(n: int, default: int, max_: int) -> int:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return default
    if n < 1:
        return default
    return min(n, max_)
