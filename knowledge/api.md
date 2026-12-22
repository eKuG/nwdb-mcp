# nwdb API surface: HTTP, SQL, gRPC, OTAP

Three listeners, no auth, no TLS. All ports loopback by default (`127.0.0.1`).
Config flags each read an env var (a flag wins): `--data-dir` (`NWDB_DATA_DIR`),
`--otlp-grpc-addr` (`NWDB_OTLP_GRPC_ADDR`), `--api-addr` (`NWDB_API_ADDR`),
`--pg-addr` (`NWDB_PG_ADDR`, empty turns it off; needs the `sql` feature, on by
default). `--graph-max-spans` (`NWDB_GRAPH_MAX_SPANS`) caps a graph query. The
API's Host check is always on: `localhost`, any IP address literal and the names in
`--api-allowed-hosts` are allowed; any other `Host` is refused with 421 (one
exception: `/healthz`).

## HTTP query API (port 4320, `NWDB_API_ADDR`)

Responses are JSON, except `/healthz` and the protobuf form of a trace. Engine
calls block and may read files, so each runs on the blocking pool. At most 64
requests run at once and the rest wait (`/healthz` and `/api/v1/stats` do not
wait). A streamed response is cut into chunks of about 64 KiB. Query parameters
are percent-decoded and `+` is a space. On the query routes an unknown parameter
name is an error, so a misspelt filter does not silently return everything.

Time parameters (`from`, `to`) are Unix nanoseconds. `to` defaults to now and
`from` to one hour before `to`. Search, and logs with `q`, cover flushed data only.

| Route | What it does | Params |
|-------|--------------|--------|
| `GET /healthz` | liveness; answers for any Host, no HEAD | none |
| `GET /api/v1/stats` | database state and counters | none |
| `GET /api/v1/traces` | list traces (no cursor) | `from`, `to`, `service`, `model`, `error`, `limit`, `annotation`, `annotation_source`, `annotation_min`, `annotation_max`, `annotation_label` |
| `GET /api/v1/traces/{trace_id}` | one trace; protobuf with `Accept: application/x-protobuf` | path `trace_id` |
| `GET /api/v1/tokens` | token totals, one row per model | `from`, `to`, `operation` (filter), `limit` |
| `GET /api/v1/graph` | entity graph of the traces that start in the range | `from`, `to`, `root`, `depth`, `direction`, `limit` |
| `GET /api/v1/entities` | entities of that graph | `from`, `to`, `type`, `q`, `limit` |
| `GET /api/v1/search` | full-text search of message text | `q`, `from`, `to`, `limit` |
| `GET /api/v1/logs` | list or search logs, newest first | `from`, `to`, `q`, `service`, `severity_min`, `trace_id`, `before`, `limit` |
| `GET /api/v1/metrics` | list metric names | `from`, `to`, `limit`, `after` |
| `GET /api/v1/metrics/series` | series of one metric | stream selectors, `limit`, `after` |
| `GET /api/v1/metrics/query` | one function over time buckets | stream selectors, `step`, `fn`, `q`, `by` |
| `GET /api/v1/metrics/exemplars` | exemplars of one metric | stream selectors, `limit` |
| `POST /api/v1/annotations` | write annotations, up to 1000 per request | JSON body |

Stream selectors: `name` (required), `from`, `to`, `kind`, `unit`, `temporality`,
`monotonic`, `semconv` (`on`, the default, or `off`), and `attr.<key>` filters.
`fn` is one of `last`, `min`, `max`, `avg`, `sum`, `count`, `increase`, `rate`,
`quantile`; `q` (0 to 1) goes only with `quantile`; `by` takes up to 3 keys,
separated by commas. Logs have no attribute filters. The logs cursor `before` has
the form `<time_ns>.<arrival>.<seq>`.

Limits: traces, search and logs default to 20 and allow 1000. Metric routes with
`limit` default to 100 and allow 1000. Tokens default to 1000 and allow 10,000.
Graph and entities default to 1000 and allow 10,000. A log page is at most 4 MiB
of values plus one record, then a cursor.

### Entity graph

`root` is an entity id (32 hex digits). `depth` (1 to 4, default 2) and
`direction` (`out`, `in`, `both`) need `root`. `type` filters by entity type and
`q` by a substring of the name. The graph is derived on read. One graph or
entities query runs at a time: a second gets 503 with `Retry-After: 1`. A query
has a 30 s deadline. It walks at most `--graph-max-spans` spans
(`NWDB_GRAPH_MAX_SPANS`, default 20,000,000); a larger range is shortened from
its start and the answer says so. `/api/v1/stats` adds `graph_queries`,
`graph_refused_busy`, `graph_cut_by_cap`, `graph_stopped_by_deadline`,
`graph_stopped_client_gone` and `graph_spans_walked`.

The parameter names the server reads: `after`, `annotation`, `annotation_label`,
`annotation_max`, `annotation_min`, `annotation_source`, `attr.<key>`, `before`,
`by`, `depth`, `direction`, `error`, `fn`, `from`, `kind`, `limit`, `model`,
`monotonic`, `name`, `operation`, `q`, `root`, `semconv`, `service`,
`severity_min`, `step`, `temporality`, `to`, `trace_id`, `type`, `unit`.

## PostgreSQL wire protocol (port 4322, `NWDB_PG_ADDR`)

Read-only SQL over the stored data, served by the `sql` crate (a SQL core on
DataFusion 56 + a catalog + the wire front end). Six tables, all bound to one
snapshot. `attr()` resolves renamed semantic-convention names at query time
(one way where the new name is wider; stored data and values are not changed).

### `traces`
`trace_id`, `start_ns`, `start_time`, `end_ns`, `end_time`, `root_service`,
`root_name`, `span_count`, `error`, `input_tokens`, `output_tokens`, `models`,
`session_id`, `user_id`

### `spans`
`trace_id`, `span_id`, `parent_span_id`, `start_ns`, `start_time`, `end_ns`,
`end_time`, `name`, `kind`, `status_code`, `status_message`, `trace_state`,
`flags`, `service_name`, `scope_name`, `scope_version`, `resource_schema_url`,
`scope_schema_url`, `operation`, `provider`, `request_model`, `response_model`,
`input_tokens`, `output_tokens`, `conversation_id`, `session_id`, `user_id`,
`agent_name`, `tool_name`, `error_type`, `resource` (JSON), `scope` (JSON),
`attrs` (JSON), `events` (JSON), `links` (JSON), `dropped_attributes_count`,
`dropped_events_count`, `dropped_links_count`, `arrival`

### `logs`
`trace_id`, `span_id`, `time_ns`, `time`, `time_unix_nano`,
`observed_time_unix_nano`, `observed_time`, `severity_number`, `severity_text`,
`body` (JSON), `attrs` (JSON), `dropped_attributes_count`, `flags`,
`event_name`, `service_name`, `scope_name`, `scope_version`,
`resource_schema_url`, `scope_schema_url`, `resource` (JSON), `scope` (JSON),
`arrival`, `seq`

### `metric_series`
`series_id`, `name`, `kind`, `temporality`, `monotonic`, `unit`, `description`,
`metadata` (JSON), `service_name`, `scope_name`, `scope_version`,
`resource_schema_url`, `scope_schema_url`, `resource` (JSON), `scope` (JSON),
`attrs` (JSON)

### `metric_points`
`series_id`, `time_ns`, `time`, `start_ns`, `start_time`, `flags`, `int_value`,
`double_value`, `count`, `sum`, `min`, `max`, `bounds`, `bucket_counts`,
`scale`, `zero_count`, `zero_threshold`, `positive_offset`, `negative_offset`,
`positive_counts`, `negative_counts`, `quantiles`, `quantile_values`,
`exemplars` (JSON)

### `annotations`
`trace_id`, `span_id`, `time_ns`, `time`, `name`, `source`, `value`, `label`,
`comment`, `arrival`

## Ingest (port 4317, `NWDB_OTLP_GRPC_ADDR`)

- **OTLP gRPC**: the standard OpenTelemetry protocol (traces, logs, metrics).
- **OTel-Arrow (OTAP)**: the Collector's `otelarrow` exporter. An OTel-Arrow
  batch is translated at the door into ordinary OTLP requests, so both protocols
  take the same path to the log.

There is no auth on the ingest listener either: anyone who can reach it can write.
