# Research: Bounded Trace Storage Growth

Paths are relative to `backend/app/` unless stated. LT = `services/langfuse_tracing.py`.

## Findings that shape the design

- Spans are snapshotted at start (`local_input`, LT:2385) and written once, at end of turn, through `end_trace` → dispatcher → store sinks (LT:2655-2744). Per-trace state can live on the root ctx and be merged into the trace input at `end_trace`, as `_input_with_tool_schemas` already does (LT:691-697).
- `start_llm_generation` is called only from `tools/agent_loop.py` (13761, 14328), with `messages` whose first element is the system prompt. One trace holds one loop thread: sub-agents, consults and handovers open their own trace (LT:2152).
- The loop rewrites history in place between calls: pruning, compaction, emergency pop, tool-gate catalog edits (agent_loop.py 8519+, 9486, 8855, 11541). A strict-prefix rule would fall back to full storage after each of these.
- Langfuse receives the same `input_payload` as the local span (LT:2822, 2851).
- Readers broken by deltas: the trace viewer (`span-inspector.tsx`, no `prior_message_count` handling), `get_trace_payload` and previews in `builtin_tools/traces.py`, the zip export (`api/v1/traces.py:708-726`), and training trajectories (`services/evaluation/training/trajectories.py:333-365`, reads the last `llm_call` as the whole transcript — silent corruption). Evaluation, health, repricing and search do not read generation input.
- The empty-retry `prior_message_count` is captured before `_compact_for_empty_recovery` rewrites the prefix (agent_loop.py 14012/14875): existing delta spans can already be wrong.
- The background-run checkpoint keeps span inputs but no root data (`tracing/background_run.py:176-187`) and trims to the latest 500 spans (`:81`).
- "Object storage configured" is not modelled (`core/config.py:2394-2415` all defaulted). Explicit env values are visible in `model_fields_set` (pattern at `config.py:3839`).
- No store-size endpoint exists. ClickHouse tables have no `PARTITION BY` (`clickhouse_client.py:53-137`).
- The PostgreSQL purge deletes 1,000 ids per batch, then the objects after commit (`services/trace_storage.py:317-430`); ClickHouse equivalent at `:581-703`. Both run from `autonomous.py:3495` under the tick lock.
- No compression or Parquet dependency; stdlib `gzip` is already used (`core/archive_reading.py:24`). `file_storage` has no copy helper.

## Decisions

### R1 — Delta encoding: longest common prefix against the previous call of the chain

**Decision**: a span stores `messages[k:]`, `prior_message_count = k` and `base_span_id` (the previous span of the chain), where `k` is the longest common prefix with the previous call's normalised list (FR-001). `k = 0` and the first call store everything (FR-003). Messages are compared after `serialize_messages` + `_to_jsonable`, with system messages already replaced by registry references (R2), so an edited system message changes one reference, not every message after it.

**Rationale**: in-place edits are routine in the loop; a strict-prefix rule would store most calls in full and miss SC-001.

**Rejected**: strict extension only (falls back too often); periodic full checkpoints every K calls (keeps a quadratic term).

### R2 — Chains and the per-trace prompt registry

**Decision**: the root ctx holds `prompt_chains` (chain key → last normalised list + span id) and `prompt_registry` (sha256 → system prompt text or tool list), merged into the trace input at `end_trace` as `prompt_registry`. Chain key = observation kind: the loop's `llm_call`, its continuation and empty-retry generations, and the forced-answer calls share one `agent_loop` chain; one-shot generations (compaction summary, activation gate, `traced_generation`) are not chained and store their messages in full, with system prompt and tools still as references. Continuation and empty-retry spans join the chain in the durable store; their Langfuse copy keeps its `delta_messages` / `prior_message_count` shape, with the count now taken after compaction (the stale-capture bug).

**Rationale**: one mechanism for every generation (Principle VIII); hashing makes a repeated version free and a changed version one new entry (FR-002).

**Rejected**: cross-trace content-addressed table (spec out of scope; FR-003a forbids cross-trace references).

### R3 — Rebuild in one backend module, on demand

**Decision**: `services/tracing/prompt_chain.py` exposes `rebuild_input(trace_input, span_inputs, span_id, resolve=)`. It walks `base_span_id` back to a full span, resolving each offloaded member once, and substitutes registry references. Readers load only the model-call inputs (`TraceReadStore.get_generation_inputs`), never whole span rows. Callers: the span payload endpoint (`?field=input&rebuild=true`), `get_trace_payload` (rebuilt once, then cached across pages), training trajectories, and the export (which writes a `rebuilt_input` per chained span into `spans.json`, FR-006). A missing base or registry entry returns the delta with `earlier_context_unavailable: true` (spec edge case). Span lists keep returning stored deltas plus `prior_message_count`, so opening a span costs what it does today (SC-006).

**Rejected**: rebuilding in the frontend (every other reader would need its own copy); rebuilding on every span-list call (slows SC-006).

### R4 — Langfuse and checkpoints

**Decision**: `_start_child_observation` takes a separate `local_input`: Langfuse gets the full (sanitised, bounded) payload as today; the local span gets the delta. The background-run `SpanRecorder` checkpoints `prompt_registry` entries alongside spans, and the lost-run trace merges them into its input (FR-003b). A delta whose base was trimmed out of the 500-span checkpoint rebuilds as "earlier context unavailable".

### R5 — Offload default and store-size readout

**Decision**: `Settings.object_storage_configured` = `s3_secret_key` set or `s3_use_aws_role`. When it is true and `trace_payload_offload_threshold_bytes` is not in `model_fields_set`, the default becomes 65,536 (FR-009). New `services/tracing/store_size.py`:
- PostgreSQL: `pg_total_relation_size` and `reltuples` for `llm_traces` and `llm_spans` (fast, approximate rows, exact bytes).
- ClickHouse: `system.parts` (`active`, `sum(rows)`, `sum(bytes_on_disk)`).
- Offloaded bytes: the latest completed storage report for category `traces` (`services/storage_report.py`), else "not measured".
- Estimate: bytes ÷ days of history (oldest `started_at`, capped at retention) × retention days, only with ≥ 7 days (FR-010).

**Rejected**: `count(*)` on spans (seconds on large stores); listing `traces/` on each page load.

### R6 — Archive file format: gzip JSONL

**Decision**: one `part-<hash>.jsonl.gz` per purge batch, one JSON object per line, `kind` ∈ `trace`/`span`/`score` (contract: `archive-format.md`). Readable by DuckDB, Athena and `zcat` (FR-014).

**Rejected**: Parquet (adds `pyarrow`, ~100 MB image growth, for a cold path); zstd (new dependency).

### R7 — Archive step and retention

**Decision**: inside both purges, after selecting the batch and before the delete: read the batch's rows, write the part file, copy offloaded objects to the archive prefix, then delete as today. Any failure stops the run without deleting that batch (FR-013); the next cycle retries. The part key is derived from the sorted batch ids, so a retry overwrites. Prefix default `trace-archive/`, outside `traces/` so storage reports and bucket policies can tell them apart. A sweep in the same cycle deletes day folders older than the archive retention. ClickHouse's 7-day TTL backstop can still drop rows unarchived when maintenance is down longer than that; documented, not changed.

**Rejected**: a separate archive bucket (second client and credentials; a prefix policy covers the access concern).
