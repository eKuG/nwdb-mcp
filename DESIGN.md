# nwdb-mcp — design

An MCP server that puts an agent-facing observability layer on top of a running
nightswatchDB instance. The storage engine (the hard 90%) is already built; this
project adds only the conversation layer.

## Goal

Let any MCP-speaking agent (Claude, etc.) answer "what's wrong with this system?"
directly against a running nwdb instance — with **token budgets enforced
server-side**, because the naive version blows up the agent's context on a single
trace (spans are tens of KB, traces are megabytes, and 92–97% of the text is
repeated context).

## Non-goals

- Not a dashboard.
- Not a second storage engine.
- Not multi-node.
- No alerting / watcher daemon (deferred — see "Future work").

We wrap the data plane; we don't touch it.

## Target deployment

**Personal run.** A single user, localhost, stdio transport. No auth, no TLS
(nwdb has neither; the MCP server inherits that). The server binds loopback.

## Architecture

```
Agent (Claude / any MCP client)
        │  stdio (default) or HTTP
        ▼
   nwdb-mcp  (Python, ~600–900 LOC)
        │
        ├──► HTTP API   127.0.0.1:4320   (typed tools: traces, logs, metrics, tokens, search, annotations)
        └──► PG wire    127.0.0.1:4322   (read-only SQL escape hatch; tables: traces, spans, logs,
                                            metric_points, metric_series, annotations + attr())
```

Two-tier data plane, deliberately:

- **Tier 1 — typed tools** over the HTTP API for the 90% cases (list, open,
  search, aggregate).
- **Tier 2 — `nwdb_sql`** passthrough over the PG wire for anything the typed
  tools don't cover. The escape hatch that makes the typed tools optional over time.

We do **not** add ingest tools: ingestion is "point your OTLP exporter at :4317",
a client-side config, not a server feature.

## Tool surface (v1)

| Tool | Backing endpoint | Notes |
|------|------------------|-------|
| `nwdb_status` | `GET /healthz`, `GET /api/v1/stats` | liveness + part/record counts |
| `nwdb_list_traces` | `GET /api/v1/traces` | filters: time range, service, model, error, annotation; `limit` + cursor |
| `nwdb_get_trace` | `GET /api/v1/traces/{id}` | **two modes** (see below) |
| `nwdb_search` | `GET /api/v1/search` | full-text over message text (the distinct-message index) |
| `nwdb_logs` | `GET /api/v1/logs` | byte-bounded pages + cursor, mirroring the server's `LOGS_PAGE_BYTES` contract |
| `nwdb_metrics` | `GET /api/v1/metrics/*` | last/min/max/avg/sum/count/increase/rate/quantile, grouped by ≤3 attributes, + exemplars |
| `nwdb_tokens` | `GET /api/v1/tokens` | the "what did this cost" question — token totals, first-class |
| `nwdb_sql` | PG wire `:4322` | read-only; `attr()` resolves renamed semconv names |
| `nwdb_annotate` | `POST /api/v1/annotations` | write-back: scores/comments on traces (humans and agents both) |

## The core design problem: context economy

This is where the project lives or dies, and it's where nwdb's design helps:

1. **`get_trace` has two modes.**
   - `mode=digest` (default): per-span header (service, operation, duration,
     status, token counts) + **distinct message bodies only**. Since nwdb already
     stores each distinct message once, the server can return span *N*'s body and
     render span *N+3* as "97% identical to span N (system prompt + tool defs)" —
     a reference, not megabytes.
   - `mode=full`: raw JSON, only when the agent explicitly asks, with a hard
     `max_tokens` and offset-based paging.
2. **Every response is budgeted.** Reuse nwdb's own contract: pages are
   byte-bounded and return a cursor when truncated. The MCP layer caps each tool
   result (e.g. 8–16k tokens) and tells the agent how to page.
3. **Follow-up tools beat fat responses.** `nwdb_get_span_body(trace_id, span_idx,
   offset, length)` — the agent drills in only where the digest pointed it.

## Milestones

- **M0 — Local sandbox (½ day).** Build/run nwdb (`cargo build` or the repo's
  Dockerfile), `--data-dir ./nwdb-data`, generate synthetic agent traces with
  `bench/tracegen`, verify via SQL and `/api/v1/traces`.
- **M1 — Read-only typed tools (1–2 days).** Python + the `mcp` SDK, stdio
  transport, config via env (`NWDB_API_ADDR`, `NWDB_PG_ADDR`). Ship `status /
  list_traces / get_trace / search / logs / metrics / tokens`.
- **M2 — Digest mode + SQL escape hatch (1 day).** The digest renderer (dedup is
  free here because the store already did the dedup), plus `nwdb_sql`.
- **M3 — Write path (½ day).** `nwdb_annotate` over `POST /api/v1/annotations`.
- **M4 — Prompts & packaging (½ day + ongoing).** MCP prompts:
  `explain_what_happened(trace_id)`, `compare_traces(a, b)`,
  `find_error_burst(service, time_range)`. Dockerfile for the server. Version-pin
  nwdb in the image.

## Risks & mitigations

| Risk | Mitigation |
|------|------------|
| **No auth/TLS on any nwdb listener** | Bind everything to localhost; if it leaves the laptop, put it behind a gateway with API keys |
| **Early-stage software, solo maintainer** | Pin the nwdb version; treat schema/API changes as breaking; keep the SQL escape hatch so tool changes don't strand the agent |
| **Context blowup on big traces** | Digest-by-default + server-enforced token budgets |
| **Object-store backend unproven** (only the Azure emulator has been run) | M0–M3 assume local disk only |

## Future work (deferred)

- **`nwdb-alertd`** — an always-on watcher that polls metrics on a timer, evaluates
  threshold rules ("CPU > 90% for 5 minutes"), and pushes to Slack/email/webhook.
  Detection (proactive, cheap, deterministic) is the daemon's job; diagnosis
  (reactive, expensive, smart) is the agent's. The user deferred this for now.

## Open questions

1. **Who runs it?** Personal/local sandbox (simplest — stdio + localhost). A shared
   team instance needs the gateway story first.
2. **Python vs TypeScript?** Python (the `mcp` SDK is the most mature here).
3. **Fork vs. wrapper?** Stay a wrapper. If nwdb grows a native MCP endpoint later,
   migrate; forking the DB to add one is a much bigger bet. (The user noted a fork
   is "fine for right now" since the core APIs aren't going to change.)
