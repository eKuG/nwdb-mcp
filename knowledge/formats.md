# nwdb on-disk formats

How the data is laid out on disk (or in a bucket). Each crate's README documents
its format and rules; this is the condensed map.

## Write-ahead log (`wal`)

A record is acknowledged only after the sync that covers it. Group commit: the
log's thread syncs a group of records and runs each record's callback in log
order. A record the log failed gets the log's error (`Fatal`). An ingest record
is `[tag] + record`, where the tag is a one-byte name for the wire format.

Damage handling:
- Damage in the middle of the log is reported and the file left alone; it used to
  be treated as the end of the log, discarding every later record and reusing its
  sequence numbers.
- A torn tail is repaired automatically.
- Replaying from a position that was already trimmed, or beyond the end of the
  log, is an error; the engine can tell the log never to number below what is
  already in data files.

## Segments / parts (`segment`)

One immutable part. A trace's spans are stored **adjacent** (time-windowed), with
a trace index and a one-row-per-trace summary. Writer and reader. Sub-modules:
`logs/`, `metrics/`, `annotation/`.

Part kinds (`PartKind`): `spans` (the default when the manifest has no `kind`),
`annotations`, `logs`, `metrics`. An unknown kind is an error.

`PartMeta` carries `PayloadTotals`: what the part's piece store holds. For an
annotation part, `rows` is the number of records, `traces` the number of distinct
trace ids, `min_start_ns`/`max_end_ns` the smallest/largest `time_ns` of its
records, `window_start_ns`/`window_ns` the window it belongs to, `files` its one
file, `payload` zero totals, and `format_version` the annotation format version.
For a log part, `rows` is the number of log records.

## Payload / piece store (`payload`)

Large text is kept out of the span rows and split into pieces; spans hold
references. Each distinct piece of text is stored **once per part** (the same
bytes give the same id). The piece store is `pieces.blk` (the blocks) +
`pieces.idx` (the index). `PieceWriter::create(dir, options)` -> `add(bytes)` ->
`finish()` (totals, and length and CRC-32C of both files). `PieceReader::open_recorded`
-> a session; `read_piece(&mut session, id, &mut out)`. Many pieces at once: ids
in ascending order, each block decompressed once. The `rope` module is how a value
is stored when part of it lives in pieces.

## Text index (`textindex`)

An inverted index over documents `(doc id: u32, bytes)`, written and read through
its own file format. The database indexes each distinct piece of message text
once, so a phrase is checked once however many spans repeat it. An index over
pieces is ~5x smaller and ~17x cheaper to build than one over spans.

## Manifest (`manifest`)

The manifest lists the parts that are live and records how far the write-ahead log
has been written into parts. Parts are immutable, so this is the one piece of
mutable metadata in the database.

- A reader calls `Manifest::current()` -> an `Arc<ManifestState>` that never
  changes; it sees a consistent set of part directories no matter what writers do
  afterwards. `current()` takes only a brief read lock on a pointer, so readers
  never wait for a commit in progress.
- A writer changes the set of parts (a flush adds parts, a compaction adds one and
  removes several) with `Manifest::commit(Edit)`. The change becomes visible to
  every reader at once, as one new numbered file.
- **One writer per data directory** (the engine takes an exclusive lock). Concurrent
  writers are not a supported mode. Conflicts between handles are still detected as
  a second line of defence.
- Each commit rewrites the whole part list, so it costs O(parts).
- The manifest directory holds one file per version, named by the version as 20
  decimal digits plus `.json` (e.g. `00000000000000000007.json`). Files are never
  modified once published. Version 0 is the empty state that exists before any
  commit. A missing manifest is never read as an empty database next to existing
  parts, and a manifest must be opened explicitly as new or as existing.

## Object-store backend (`store`)

With `--object-store` the manifest and the parts live in a bucket (`s3://`, `az://`,
`gs://`, `file://` or `memory://`; HTTPS needs the system's root certificates). Local
disk is the default. In bucket mode `--local-bytes` is the most bytes of parts kept on
the local disk (default 20 GiB), and `--store-cache-bytes` is the memory for blocks read
from the bucket (default 256 MiB). Suffix ranges ("the
last N bytes") are never sent: a storage emulator answers them wrongly, and the
database knows every size. An error whose causes include an I/O error of kind
end-of-file or not-found is `Other`: the object is not known to be missing. A
range that is not fully inside the object is an error, not a short answer.
