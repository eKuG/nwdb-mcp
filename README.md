# nwdb-mcp

An MCP server that puts an agent-facing observability layer on top of a running
[nightswatchDB](https://github.com/eKuG/nightswatchDB) instance.

## What it is

A single Python process that speaks MCP (Model Context Protocol) to any agent
(client) and exposes nwdb's query and write surfaces as MCP tools. The storage
engine (the hard 90%) is already built; this project adds only the conversation
layer.

## Two-tier data plane

- **Typed tools** over the HTTP API for the 90% cases (list, open, search, aggregate).
- **`nwdb_sql`** passthrough over the PG wire for anything the typed tools don't cover.

## Three contracts the server upholds

Each of these was a past bug; the tests now enforce them.

1. **The schema and the handler agree on names.** Every tool's input schema
   declares the wire names (`from`, `to`, `q`, ...), and the handler reads
   exactly those names out of the arguments dict. There is no `**arguments`
   unpacking, so a schema that advertises `from` can never meet a handler that
   expects `from_ns`.

2. **A failure is never a success.** A handler that cannot reach the database,
   or a database that rejects a write, raises; the dispatcher turns that into
   `is_error=True`. An HTTP 503 on `/healthz` is an error, not `{"ok": true}`.

3. **The event loop is never blocked.** The handlers are synchronous (httpx,
   pg8000); the dispatcher runs each in a worker thread, so a slow query
   cannot stall the server. Every PG socket operation carries a timeout.

## Context economy

`get_trace` has two modes:
- `mode=digest` (default): per-span header + **the full conversation** (input,
  output, instructions, tool results), with **distinct content only** — a span
  whose entire conversation is identical to an earlier one is rendered as a
  reference, not a repetition. The dedup key covers the whole conversation, so
  two spans with the same prompt but different answers are not conflated.
- `mode=full`: raw span objects, only when the agent explicitly asks.

Both modes paginate: the renderer measures the **final serialized output** and
shrinks it to the requested `max_tokens`, returning a `next_offset` cursor when
spans remain, so the agent can fetch the next page. The reported `approx_tokens`
matches the real size (a fixed point, not an estimate taken before the metadata
was added).

## Setup

```bash
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

## Run

```bash
# Point at a running nwdb instance
export NWDB_API_ADDR=127.0.0.1:4320
export NWDB_PG_ADDR=127.0.0.1:4322

# Run the server (stdio transport)
nwdb-mcp
```

## Run in Docker (end to end)

The whole stack — nightswatchDB plus the MCP server's test client — runs in a
container, so the end-to-end path can be exercised without a local Python setup:

```bash
# Build the image and run the end-to-end test client against a nwdb instance.
docker compose run --rm mcp-test
```

`docker-compose.yml` starts a `nightswatchdb` instance and an `mcp-test`
service that runs the server's integration tests against it. The MCP server
itself speaks stdio, so it is normally launched by an MCP client (Claude
Desktop, etc.) rather than run as a long-lived service; the compose file
provides the database side and a way to run the client round-trip.

> **Note:** this machine has no docker daemon, so the image is not built or run
> here. The `Dockerfile` and `docker-compose.yml` are provided so the
> containerized end-to-end test can be run on a machine that has one.

## Tools

| Tool | What it does |
|------|--------------|
| `nwdb_status` | Liveness and basic state |
| `nwdb_list_traces` | List traces matching filters (`from`/`to` in ns) |
| `nwdb_get_trace` | Open a single trace (digest or full, paginated) |
| `nwdb_search` | Full-text search over message text (`q`) |
| `nwdb_logs` | List or search logs, with a `before` pagination cursor |
| `nwdb_metrics` | Query metrics over time buckets (`step` in ns, `q` for quantile) |
| `nwdb_tokens` | Token totals over a time range, per operation |
| `nwdb_sql` | Run read-only SQL (the escape hatch) |
| `nwdb_annotate` | Attach a score/comment to a trace or span |

## License

MIT
