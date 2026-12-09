# Contract: Trace archive format

## Layout

```text
<trace_archive_prefix>YYYY/MM/DD/part-<batch-hash>.jsonl.gz
<trace_archive_prefix>YYYY/MM/DD/payloads/<trace_id>/<original object path under traces/<trace_id>/>
```

- `YYYY/MM/DD` = UTC day of the trace's `started_at`. A purge batch spanning two days writes one part per day.
- `<batch-hash>` = first 16 hex of sha256 over the sorted trace ids in that part: a retried batch rewrites the same key (R7).

## Part file

Gzip-compressed JSON Lines, UTF-8. One object per line:

| `kind` | Other fields |
|---|---|
| `trace` | every `llm_traces` column, `input`/`output`/`metadata` as stored (offload envelopes keep their original object key) |
| `span` | every `llm_spans` column, as stored |
| `score` | every score column, as stored |

Lines of one trace are contiguous: `trace` first, then its spans, then its scores. An offload envelope's object is found at `payloads/<trace_id>/…` in the same day folder.

## Guarantees

- Rows are deleted only after the part file and every payload copy succeeded (FR-013).
- Day folders older than `trace_retention_days + trace_archive_retention_days` are deleted by the maintenance cycle, whether archiving is on or off (object storage configured).
- Readable without the platform: `duckdb -c "select * from read_json_auto('part-*.jsonl.gz')"`.
