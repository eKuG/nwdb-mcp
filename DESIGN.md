# nwdb-mcp: design

An MCP server that puts an agent-facing observability layer on top of a running
NightsWatchDB instance. The database does storage and queries. This project adds
only the conversation layer.

## Goal

Let an MCP client answer "what is wrong with this system?" against a running
NightsWatchDB, with **token budgets enforced by the server**. A naive wrapper
fills an agent's context with a single trace: spans are tens of KB, traces are
megabytes, and most of the text is repeated.

## Non-goals

- Not a dashboard.
- Not a second storage engine.
- Not multi-node.
- Not an alerting daemon.

The server wraps the database. It does not change it.

## Target deployment

**Personal run.** One person, localhost, stdio transport. The database has no
authentication or TLS, and this server adds none.

## Architecture

```
MCP client
        |  stdio
        v
   nwdb-mcp  (Python)
        |
        |--> HTTP API   127.0.0.1:4320   typed tools: status, traces, search, logs,
        |                                metrics, tokens, annotations
        '--> PG wire    127.0.0.1:4322   read-only SQL: traces, spans, logs,
                                         metric_points, metric_series, annotations, attr()
```

Two tiers on purpose:

- **Typed tools** over the HTTP API for the common cases (list, open, search,
  aggregate).
- **`nwdb_sql`** over the PostgreSQL wire for what the typed tools do not cover.

There are no ingest tools. Ingest is an OTLP exporter pointed at `:4317`, which
is client configuration.

## Tool surface

| Tool | Backing endpoint | Notes |
|------|------------------|-------|
| `nwdb_status` | `GET /healthz`, `GET /api/v1/stats` | liveness and database counters |
| `nwdb_list_traces` | `GET /api/v1/traces` | time range, service, model, error, `limit`; no cursor |
| `nwdb_get_trace` | `GET /api/v1/traces/{id}` | digest or full mode (below) |
| `nwdb_search` | `GET /api/v1/search` | full-text search of message text in flushed data |
| `nwdb_logs` | `GET /api/v1/logs` | text, time, severity, trace ID; pages backward with `before` |
| `nwdb_metrics` | `GET /api/v1/metrics/query` | one function over time buckets; group by up to 3 attributes, filter by attribute |
| `nwdb_tokens` | `GET /api/v1/tokens` | input and output totals per model; `operation` is a filter |
| `nwdb_sql` | PG wire `:4322` | one read-only statement; at most 1,000 rows |
| `nwdb_annotate` | `POST /api/v1/annotations` | score or comment on a trace or span |

## The core design problem: context economy

1. **`nwdb_get_trace` has two modes.**
   - `mode=digest` (default): a header per span (service, operation, duration,
     status, token counts) and its conversation. A conversation equal to an
     earlier one becomes a reference to that span. An input that extends the
     earlier input shows only the new part.
   - `mode=full`: raw spans, on request.
2. **Responses are budgeted.** `NWDB_MCP_MAX_TOKENS` caps the estimated size of
   list, search, log, metric, token, SQL and trace results. A caller of
   `nwdb_get_trace` can ask for less, not more. Trimmed results say so.
3. **Follow-up calls beat large responses.** `nwdb_get_trace` pages spans with
   `offset`. With `span_index` and `conversation_offset` it returns one span's
   conversation in chunks.

## Risks and mitigations

| Risk | Mitigation |
|------|------------|
| No authentication or TLS on any database listener | Keep everything on localhost. Put a gateway with authentication in front before it leaves the machine. |
| The database is early-stage software | Pin its commit. Treat API and table changes as breaking. SQL covers gaps in the typed tools. |
| Context blowup on large traces | Digest by default and server-enforced budgets. |
| Object-store mode is less proven than local disk | The compose stack and tests use local disk only. |

## Not built

- HTTP transport.
- MCP prompts.
- Tools for the entity graph.
- A tool that lists metric names.
- An alerting daemon.
