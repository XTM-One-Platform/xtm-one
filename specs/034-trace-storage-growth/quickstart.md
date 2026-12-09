# Quickstart: validating Bounded Trace Storage Growth

## Prerequisites

- Dev stack running with MinIO (`docker compose -f docker-compose.yml -f docker-compose.dev.yml up`), tracing on (`TRACING_STORE_PROVIDER=postgres`), payload storage on.
- An admin account and an agent with at least two tools.
- Worker restarted after backend changes (it does not hot-reload).

## 1. Deltas and rebuild (US1, SC-001, SC-003)

1. Ask the agent a question that needs about 20 tool rounds.
2. Measure the trace's stored payload:
   ```sql
   SELECT sum(pg_column_size(input)) FROM llm_spans WHERE trace_id = '<id>' AND name = 'llm_call';
   ```
   Compare with the same prompt on `main`: ≥ 80 % smaller at 50 calls (SC-001); doubling the rounds at most 2.2× the size (SC-002).
3. Open the trace. A late `llm_call` shows its few new messages and "N earlier messages". **Show full prompt** loads the rebuilt input; it matches the prompt the provider received (compare with the Langfuse export or a provider debug log).
4. Download the export bundle; each format-2 span in `spans.json` has `rebuilt_input` ([contracts/trace-api.md](contracts/trace-api.md)).
5. Ask the agent to inspect its own last trace with `get_trace_payload`: it gets the full prompt.

**Baseline (simulated, 2026-12-08)**: a loop with a 10 KB system prompt, 25 tools, and a 2.5 KB step per call, encoded with `prompt_chain` before and after. Not yet measured on a live stack.

| Calls | Before | After | Saved |
|---|---|---|---|
| 20 | 0.83 MB | 0.07 MB | 91.6 % |
| 50 | 4.08 MB | 0.16 MB | 96.2 % |
| 100 | 14.81 MB | 0.30 MB | 98.0 % |

Doubling 50 → 100 calls: before ×3.63, after ×1.91 (SC-002). A prune rewriting an early message every 10 calls costs under 1 point. Not covered: a system message edited in place on every call (for example, the tool-gate catalog) restarts the delta at that message on each call.

## 2. Redeploy mid-turn (FR-003a, FR-003b)

1. Start a long turn, then restart the backend while it runs.
2. The resumed turn's trace: its first `llm_call` has no `prior_message_count`; every span rebuilds without "earlier context unavailable".
3. The cut trace opens and rebuilds on its own.

## 3. Offload default (US2)

With object storage set and no `TRACE_PAYLOAD_OFFLOAD_THRESHOLD_BYTES`, record a span whose input exceeds 64 KiB: its `input` is an offload envelope, and **Load full payload** returns it. With the variable set to `1048576`, the same span stays inline.

## 4. Store size (US3)

Settings → Observability shows rows and bytes for both tables. Compare bytes with:

```sql
SELECT relname, pg_total_relation_size(oid) FROM pg_class WHERE relname IN ('llm_traces','llm_spans');
```

Within 5 % (SC-004). A non-admin calling `GET /api/v1/settings/observability/storage` gets `403`.

## 5. Archive (US5)

1. Enable archiving, set retention to 1 day, and back-date a few traces' `started_at` by 3 days.
2. Trigger maintenance (or wait for the purge tick).
3. `mc ls local/<bucket>/trace-archive/` lists the day folder; `zcat part-*.jsonl.gz | head` shows `trace`, `span`, `score` lines ([contracts/archive-format.md](contracts/archive-format.md)); the rows are gone.
4. Stop MinIO, back-date more traces, run the purge: the rows stay and the log names the failed batch (SC-005).

## Automated tests

```bash
cd backend && pytest tests/ -k "prompt_chain or trace_archive or store_size or trace_payload" -n 4
```

Integration tests need Postgres, Redis and MinIO up.
