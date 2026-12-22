# nwdb-mcp

An MCP server for [NightsWatchDB](https://github.com/eKuG/NightsWatchDB), the
self-hosted database built for OpenTelemetry and LLM agent traces. Inspect
traces, search logs, query metrics, aggregate token usage and attach annotations
from any MCP client.

> **Status: early development.** The server exposes nine tools over stdio.
> It can run locally alongside NightsWatchDB or in a container. NightsWatchDB
> has no authentication or TLS on its listeners, so the default setup is for
> personal, local use.

## Why an MCP server

Agent traces contain repeated prompts, tool definitions and conversation
history. Sending entire traces to a model can consume a large part of its
context window before it reaches the first failure.

nwdb-mcp puts a query layer between an MCP client and NightsWatchDB:

- **Trace digests by default.** Span identifiers, parent relationships,
  duration, status, errors and token counts stay alongside conversation content.
  Repeated conversations and growing input history are represented by references.
- **Drill down when needed.** Inspect raw spans or request a single span's
  conversation in chunks, with cursors for subsequent pages.
- **Budgeted responses.** Estimate the serialized response size, trim large
  lists and metric results, and disclose truncation. The server's configured
  token budget caps the budget a client can request.
- **SQL for flexible queries.** Read the database's PostgreSQL-compatible
  tables. SELECT and WITH queries have a server-side row limit before their
  results are returned to the client.
- **Write back observations.** Attach scores and comments to traces or spans
  and surface rejected annotations as tool errors.

## How it works

```text
MCP client
    |
    | stdio
    v
nwdb-mcp (Python)
    |                            |
    | HTTP :4320                 | PostgreSQL wire :4322
    v                            v
         NightsWatchDB
                ^
                | OTLP gRPC :4317
                |
         OpenTelemetry SDK / Collector
```

The MCP process queries an existing NightsWatchDB instance. Applications send
their OpenTelemetry data directly to the database.

## Getting started

Python 3.11 or newer is required; the container image uses 3.12. Install the server
from this checkout with [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/eKuG/nwdb-mcp.git
cd nwdb-mcp
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

Start NightsWatchDB using its [setup instructions](https://github.com/eKuG/NightsWatchDB#readme)
or the Docker setup below. Then start the MCP server:

```bash
export NWDB_API_ADDR=127.0.0.1:4320
export NWDB_PG_ADDR=127.0.0.1:4322
nwdb-mcp
```

For an MCP client that uses an `mcpServers` JSON configuration, use the absolute
path to the executable in the virtual environment:

```json
{
  "mcpServers": {
    "nwdb": {
      "command": "/absolute/path/to/nwdb-mcp/.venv/bin/nwdb-mcp",
      "env": {
        "NWDB_API_ADDR": "127.0.0.1:4320",
        "NWDB_PG_ADDR": "127.0.0.1:4322",
        "NWDB_MCP_MAX_TOKENS": "12000"
      }
    }
  }
}
```

The MCP client launches the process over stdio. Keep the database running
while using the tools.

## Tools

| Tool | What it does |
|---|---|
| `nwdb_status` | Check database health and statistics |
| `nwdb_list_traces` | List trace summaries by time, service, model or error status |
| `nwdb_get_trace` | Open a trace in digest or full mode, with span and conversation pagination |
| `nwdb_search` | Search stored message text |
| `nwdb_logs` | List or search logs, with severity, trace ID and backward pagination filters |
| `nwdb_metrics` | Query metric buckets and group or filter by attributes |
| `nwdb_tokens` | Input and output token totals per model, optionally filtered by operation |
| `nwdb_sql` | Run a single read-only SQL statement |
| `nwdb_annotate` | Write a score or comment on a trace or span |

Time filters are integer Unix nanoseconds. A metric `step` is an integer number
of nanoseconds. Quantile queries take a `q` between 0 and 1.

### Example tool calls

Find recent errors:

```json
{"service": "agent", "error": true, "limit": 10}
```

Open one of the returned trace IDs with `nwdb_get_trace`:

```json
{"trace_id": "00000000000000000000000000000001", "mode": "digest", "max_tokens": 2000}
```

To page through spans, pass the returned `next_offset` as `offset`. To drill
into an oversized conversation, pass `span_index` and use
`conversation_next_offset` as the next `conversation_offset`.

For SQL, use the tables exposed by NightsWatchDB. For example:

```sql
SELECT root_service, count(*) AS traces
FROM traces
GROUP BY root_service
ORDER BY traces DESC
LIMIT 20;
```

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `NWDB_API_ADDR` | `127.0.0.1:4320` | NightsWatchDB HTTP API |
| `NWDB_PG_ADDR` | `127.0.0.1:4322` | Read-only PostgreSQL wire endpoint |
| `NWDB_MCP_MAX_TOKENS` | `12000` | Approximate per-response token budget |

The estimate uses the length of serialized JSON at roughly four characters
per token. Actual token counts depend on the model. Large responses can omit
content or request a narrower query. `nwdb_sql` returns at most 1,000 rows,
before response-budget trimming. For SELECT and WITH the limit is applied in
the database.

## Run the Docker stack

The database checkout is a separate dependency. The compose file builds it
from the `nightswatchdb/` directory and uses the database's image unchanged.
The commit below is the tag `checkpoint-14`.

```bash
git clone https://github.com/eKuG/NightsWatchDB.git nightswatchdb
git -C nightswatchdb checkout 1a96f97ed32a0fee8746c6c00a13431b353a5c53
docker compose build
docker compose up -d nightswatchdb
docker compose run --rm mcp-test
```

The smoke test launches the MCP process, discovers its tools and exercises
health, trace listing, SQL and logs over the database's live endpoints.
All published database ports bind to localhost.

Stop the stack with `docker compose down`.

## Compatibility

Checked against NightsWatchDB `checkpoint-14`. The entity graph routes of that
checkpoint (`/api/v1/graph`, `/api/v1/entities`) are not exposed as tools yet.

## Tests

```bash
.venv/bin/python -m pytest -q
```

Unit tests cover digest rendering and pagination, response budgets, HTTP
contracts, SQL statement wrapping and MCP tool dispatch. Integration tests
use a running NightsWatchDB instance and skip when it is unavailable.

CI runs the unit tests and the Docker smoke test on every push and pull request
([workflow](.github/workflows/ci.yml)).

## Repository layout

| Path | What it is |
|---|---|
| `src/nwdb_mcp/` | MCP tools, HTTP client, SQL client, digest renderer and API contracts |
| `tests/` | Unit and live integration tests |
| `scripts/` | Synthetic trace ingestion and Docker smoke test |
| `knowledge/` | Notes on the database's APIs, crates and storage formats |
| `DESIGN.md` | Design and reasoning |
| `Dockerfile` | MCP server image |
| `docker-compose.yml` | Local database and smoke-test stack |

## License

[Apache-2.0](LICENSE), the same license as NightsWatchDB.
