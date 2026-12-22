# nwdb knowledge graph: entry point

These are notes on the **NightsWatchDB** database (github.com/eKuG/NightsWatchDB), written
against the tag `checkpoint-14` (commit `1a96f97`). The database's own docs win when they
differ from these notes. Read this file first, then the detail file you need.

## What NightsWatchDB is

A self-hosted, single-process database for OpenTelemetry **traces, logs and metrics**, written in
Rust, tuned for LLM/agent traces. Its core bet: agent traces are 92–97% repeated text (every model
call re-sends the system prompt, tool defs, and the whole conversation), so it **stores each distinct
message once** and lets spans reference it. Analytical, append-only, immutable parts.

## The three listeners (ports)

| Port | Protocol | Direction |
|------|----------|-----------|
| 4317 | OTLP gRPC + OTel-Arrow (OTAP) | **ingest** (write) |
| 4320 | HTTP/JSON query API | **query** (read) |
| 4322 | PostgreSQL wire protocol | **query** (read-only SQL) |

No authentication or TLS on any listener. No PromQL (metrics are queried through SQL/HTTP).
The HTTP API also serves an entity graph derived at read time (`/api/v1/graph`, `/api/v1/entities`).

## Detail files

- **`crates.md`**: the 14 crates (purpose, key types, dependencies).
- **`api.md`**: every HTTP route + query param, every SQL table + column, the gRPC/OTAP doors.
- **`formats.md`**: the on-disk formats: WAL, segment/part, manifest, payload/piece store, text index.
- **`graph.json`**: the same knowledge as machine-readable nodes + edges (crates, endpoints, tables,
  formats) for programmatic lookup.

## The data path (write)

```
sender → OTLP/OTAP door (otlp, otap crates)
       → WAL append + fsync (wal crate, group commit)
       → memory buffer (engine crate)
       → flush → immutable parts (segment crate)
       → part list published (manifest crate)
       → parts on disk or in a bucket (store crate)
```

## The data path (read)

```
HTTP/PG client → server crate (routes) → engine (snapshot) → segment/textindex/payload readers
```

## Key architectural invariants

- **One writer per data directory** (engine takes an exclusive lock); concurrent writers unsupported.
- **Parts are immutable**; the manifest is the one mutable piece of metadata (a numbered JSON per version).
- **A trace's spans are stored adjacent** (time-windowed), with a trace index and a one-row-per-trace
  summary, so "open a trace" is one lookup + one contiguous read.
- **Repeated text is stored once** (piece store); spans hold references; the text index is over distinct
  messages, so a phrase is checked once however many spans repeat it.
- **Renamed semantic-convention names find each other at query time** (semconv crate); stored data is
  never rewritten.
