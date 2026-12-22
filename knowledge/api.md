# nwdb API surface — HTTP, SQL, gRPC, OTAP

Three listeners, no auth, no TLS. All ports loopback by default (`127.0.0.1`).
Config flags each read an env var (a flag wins): `--data-dir` (`NWDB_DATA_DIR`),
`--otlp-grpc-addr` (`NWDB_OTLP_GRPC_ADDR`), `--api-addr` (`NWDB_API_ADDR`),
`--pg-addr` (`NWDB_PG_ADDR`, empty turns it off; needs the `sql` feature, on by
default). The API's Host check is always on: a request whose `Host` header is not
allowed is refused with 421 (one exception: `/healthz`).

## HTTP query API (port 4320, `NWDB_API_ADDR`)

Every response is JSON except `/healthz` and the protobuf form of a trace. Engine
calls block and may read files, so each runs on the blocking pool; at most 64
requests run at once (a `Semaphore`), the rest wait. A streamed response is cut
into ~64 KiB chunks. Query params are percent-decoded; `+` is a space; an unknown
param name is an error (a misspelt filter does not silently return everything).

| Route | What it does | Params |
|-------|--------------|--------|
| `GET /healthz` | liveness; answers for any Host, no HEAD | — |
| `GET /api/v1/stats` | database state | — |
| `GET /api/v1/traces` | list traces | `from`,`to`,`service`,`model`,`error`,`limit`,`annotation`,`annotation_source`,`annotation_min`,`annotation_max`,`annotation_label` |
| `GET /api/v1/traces/{trace_id}` | one trace; protobuf via `ACCEPT: application/x-protobuf` | path `trace_id` |
| `GET /api/v1/tokens` | token totals | `from`,`to`,`model`,`by`,`limit` |
| `GET /api/v1/search` | full-text search of message text | `q`,`from`,`to`,`limit` |
| `GET /api/v1/logs` | list / search logs | `from`,`to`,`severity_min`,`limit`, attr filters |
| `GET /api/v1/metrics` | list metric names | — |
| `GET /api/v1/metrics/series` | metric series | — |
| `GET /api/v1/metrics/query` | last/min/max/avg/sum/count/increase/rate/quantile over time buckets, grouped by up to 3 attributes | `name`,`from`,`to`,`step`,`unit`,`kind`,`monotonic`,`temporality`,`operation`,`by`,`limit`, attr filters |
| `GET /api/v1/metrics/exemplars` | exemplars (trace_id links via OTAP) | — |
| `POST /api/v1/annotations` | write annotations; up to 1000 items per request | JSON body |

Defaults: `DEFAULT_LIMIT = 20`, `MAX_LIMIT = 1000`. Log pages are byte-bounded
(`LOGS_PAGE_BYTES = 4 MiB`): a reply is at most that plus one record, then a
cursor. Token routes: `TOKENS_DEFAULT_LIMIT = 1000`, `TOKENS_MAX_LIMIT = 10_000`.

The params catalog (every name the server reads): `after`, `annotation`,
`annotation_label`, `annotation_max`, `annotation_min`, `annotation_source`,
`before`, `by`, `error`, `from`, `kind`, `limit`, `model`, `monotonic`, `name`,
`operation`, `q`, `semconv`, `service`, `severity_min`, `step`, `temporality`,
`to`, `trace_id`, `unit`.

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
