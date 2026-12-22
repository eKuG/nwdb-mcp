# nwdb crates: purpose, key types, dependencies

14 crates. Dependency lists are exact (regular vs dev, from each Cargo.toml).

## Layer 0: foundation

### `core` (nwdb-core): deps: none
The types every other crate shares. `TraceId`, `SpanId`, `Error`/`Result`,
time windows (`window_start`), `BatchLimits` (byte-bounded buffers). The span
table: schema, `SpanRecord`, `SpanBatchBuilder`, `SpanColumns`. The seven origin
columns (`resource`, `service_name`, `resource_schema_url`, `scope`, `scope_name`,
`scope_version`, `scope_schema_url`) are **dictionary columns**: the builder stores
each distinct value once per batch and each row holds a 4-byte key, so a large
resource shared by many spans is not copied into every row. The log table
(`log_schema`, `LogRecord`, `LogBatchBuilder`, `LogColumns`) and metric tables
(`metric_schema`, `series_schema`, `points_schema`, `MetricRecord`,
`MetricBatchBuilder`, `MetricColumns`, `METRIC_WINDOW_NS`). `TraceSummary`,
`SummaryBuilder`, `summary_schema`. `PartMeta` with `PayloadTotals` and `PartKind`
(`spans` default, `annotations`, `logs`, `metrics`). `table_of` says whether a
batch is a span/log/metric batch and refuses anything else.

### `payload` (nwdb-payload): deps: core; dev: testkit
Large-text storage for parts. Agent traces re-send the system prompt, tool defs,
and the whole conversation, so 92–97% of a part's text repeats earlier text.
Each distinct piece of text is stored **once per part**; span rows reference it.
Knows nothing about spans or OTLP. The cut decision lives in
`nwdb_core::PayloadSplitter` (implemented for OTLP by `nwdb_otlp::OtlpSplitter`).
`rope` (how a value is stored when part of it lives in pieces),
`json_array_elements` (the JSON array scanner), `PieceWriter`/`PieceReader`
(the piece store, `pieces.blk` + `pieces.idx`). Same bytes -> same id.

### `textindex` (nwdb-textindex): deps: core; dev: testkit
The full-text index: an inverted index over documents `(doc id: u32, bytes)`,
written and read through its own file format. Knows nothing about spans, traces
or parts. The database indexes each distinct piece of message text once, so a
phrase is checked once however many spans repeat it (experiment B measured this:
an index over pieces is ~5x smaller and ~17x cheaper to build than one over spans).

## Layer 1: log & metadata

### `wal` (nwdb-wal): deps: core; dev: testkit
The write-ahead log. An ingest request is appended and acknowledged to the sender
only after the log is synced to disk. Group commit: the log's thread syncs a group
of records and runs each record's callback in log order. A record the log failed
gets the log's error (`Fatal`). Damage in the middle of the log is reported and
the file left alone; a torn tail is repaired automatically.

### `manifest` (nwdb-manifest): deps: core
The manifest lists the parts that are live and records how far the write-ahead log
has been written into parts. Parts are immutable, so this is the one piece of
mutable metadata. A reader calls `Manifest::current()` -> an `Arc<ManifestState>`
that never changes. A writer changes the set of parts with `Manifest::commit(Edit)`;
the change becomes visible to every reader at once, as one new numbered file.
**One writer per data directory** (exclusive lock). Each commit rewrites the whole
part list, so it costs O(parts). Files are named by version as 20 decimal digits
plus `.json` (e.g. `00000000000000000007.json`), never modified once published.
Version 0 is the empty state before any commit.

## Layer 2: storage format

### `segment` (nwdb-segment): deps: core, payload, textindex; dev: testkit
One immutable part: span rows with a trace's spans **adjacent** (time-windowed),
a trace index, and a per-trace summary. Writer and reader. Sub-modules: `logs/`,
`metrics/`, `annotation/`. The part writer applies the `PayloadSplitter` and
decides which cuts are worth a piece (a floor on their length, a ceiling on their
number).

### `store` (nwdb-store): deps: core, manifest; dev: segment, payload, textindex
The storage abstraction: local disk or an object store (`s3://`, `az://`, `gs://`).
`bucket.rs`, `cache.rs`, `counted.rs`, `object.rs`, `part.rs`, `runtime.rs`,
`testing.rs`. Suffix ranges ("the last N bytes") are never sent (a storage
emulator answers them wrongly, and the database knows every size). An error whose
causes include an I/O error of kind end-of-file or not-found is `Other`: the
object is not known to be missing.

## Layer 3: ingest doors

### `otlp` (nwdb-otlp): deps: core, payload, semconv; dev: segment, testkit
The OTLP receiver/decoder/splitter. `decode.rs`, `encode.rs`, `metrics.rs`,
`repair.rs`, `splitter.rs`, `stream.rs`, `walk.rs`, `wire.rs`. An OTel-Arrow
batch is translated at the door into ordinary OTLP requests, so both protocols
take the same path to the log. The `graph` module derives the entity graph from the
span rows of whole traces.

### `otap` (nwdb-otap): deps: none; dev: core, otlp
Decodes the OpenTelemetry Arrow (OTAP) wire format of one gRPC stream into OTLP
export requests, for traces, logs and metrics. No async runtime, no gRPC or
protobuf library; the caller hands it the bytes of each `BatchArrowRecords`
message. A `Stream` holds the Arrow dictionaries of one gRPC stream; after any
error from `decode` the stream cannot be used again. `measure` reads the message
and its IPC headers and allocates nothing from what they declare.

### `semconv` (nwdb-semconv): deps: none
Names that mean the same thing in the OpenTelemetry semantic conventions, as two
sorted static tables: attribute keys and metric names. `attr_names("http.method")`
-> `Some(["http.method", "http.request.method"])`; `current_attr("db.statement")`
-> `"db.query.text"`; `current_metric("cpu.time")` -> `"system.cpu.time"`. An
accepted rename is a directed pair, old name to new name; each old name has one
new name and there is no cycle, so the pairs form a forest. A rename is two-way
or one-way: asking for the generic new name may read the old specific name; the
reverse is wrong (`db.cassandra.keyspace` would find the `db.namespace` of every
database).

## Layer 4: the engine

### `engine` (nwdb-engine): deps: core, wal, segment, textindex, manifest, store; dev: testkit
The storage engine. It wires the write-ahead log, a memory buffer, immutable parts
and the manifest together: a request is logged, acknowledged once durable, visible
to queries, later written into parts, and survives a crash at any point. It is a
library; the OTLP door and the server call it.

**Life of a request:**
1. A door calls `ingest(tag, record, batches, on_durable)`: the bytes in its own
   wire format, a one-byte tag naming the format, and the already-decoded batches
   (span/log/metric table). The engine checks the tag has a decoder, the batches
   have the schema of one of the three tables, and that the buffer and log have
   room (`Unavailable` otherwise, nothing changed), then appends `[tag] + record`
   to the log.
2. The log's thread syncs a group of records and runs each record's callback in
   log order. The callback only pushes the result onto a queue.
3. The applier thread pops the queue in order, inserts the batches into the active
   buffer, and only then calls `on_durable(Ok)`. Data is never visible before it
   is durable, and an acknowledged sender can read its own write.

Modules: `bucket.rs`, `compaction.rs`, `flush.rs`, `logs.rs`, `maintenance.rs`,
`metric_math.rs`, `metric_read.rs`, `query.rs`, `scan/` (annotations, logs,
metrics, spans, traces), `search.rs`, `split.rs`, `rows.rs`, `rivals.rs`,
`whole.rs` (walks every whole trace that starts in a time range, for the graph
routes), `replace_tests.rs`, plus `bin/nwdb-crashtest.rs` (a test tool, the child process
of the engine's crash tests).

## Layer 5: query & serve

### `sql` (nwdb-sql): deps: core, engine, otlp, semconv; dev: wal
Ad-hoc SQL over the stored data, read-only. Three parts: a SQL core on
**DataFusion 56** that sees storage only as tables returning Arrow batches; a
catalog that makes common PostgreSQL clients work; and a
**PostgreSQL wire front end** (`wire`) that serves the core over TCP. The `tables`
module implements the six tables over the storage engine: `traces`, `spans`,
`logs`, `metric_series`, `metric_points`, `annotations`. `attr()` resolves
renamed semantic-convention names at query time.

### `server` (nwdb-server): deps: sql, core, engine, store, otlp, otap, wal, semconv; dev: testkit
The main binary (`main.rs`). Runs the HTTP query API, the gRPC ingest listener,
and the PostgreSQL wire listener. Sub-modules: `api/` (HTTP routes), `api_metrics.rs`
(metrics routes), `api/graph.rs` (graph and entities routes), `config.rs` (flags + env), `door/` (ingest doors), `serve.rs`
(listener setup), `store.rs`, `limits.rs`, `api/body` (request body handling),
`api/annotate.rs` (annotation write path). The API's Host check is always on:
every request whose `Host` header is not allowed is refused with 421 (the one
exception is `/healthz`). `localhost` and any IP address literal are always
allowed; `--api-allowed-hosts` lists the other names.

### `testkit` (nwdb-testkit): deps: core
Test helpers: in-memory FS (`fs.rs`), roundtrip fixtures (`parts.rs`), proto
builders (`proto.rs`), alloc (`alloc.rs`), mem (`mem.rs`), wait (`wait.rs`).
