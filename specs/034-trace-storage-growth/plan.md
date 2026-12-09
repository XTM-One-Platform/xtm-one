# Implementation Plan: Bounded Trace Storage Growth

**Branch**: `perf/1535-trace-storage-growth` | **Date**: 2026-12-08 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `specs/034-trace-storage-growth/spec.md`

## Summary

Model-call spans stop repeating the prompt. Each `llm_call` stores the messages that differ from the previous call of its chain, the count of identical leading messages, and the id of the span it continues. System messages and tool lists become hash references into a per-trace registry on the trace input. A shared rebuild function restores the full prompt for the viewer, the agent trace tools, the export and training trajectories. Around that: a 64 KiB offload default with object storage, an admin store-size readout, documentation, and opt-in gzip-JSONL archiving inside the existing purge.

## Technical Context

**Language/Version**: Python 3.14 (backend), TypeScript strict / React 19 (frontend)

**Primary Dependencies**: FastAPI, SQLAlchemy 2 async, MinIO client, TanStack Query; no new dependency (stdlib `gzip`, research R6)

**Storage**: PostgreSQL `llm_traces` / `llm_spans` JSONB `input`; ClickHouse mirror tables; object storage under `traces/` and a new archive prefix

**Testing**: pytest (unit + `integration` marker against Postgres/MinIO), Playwright for the viewer and settings

**Target Platform**: Linux containers, multi-replica

**Project Type**: web service + web app

**Performance Goals**: SC-001 (≥ 80 % payload reduction at 50 calls), SC-006 (no slower span open at p95)

**Constraints**: trace writes stay best-effort and never fail a turn; Langfuse keeps receiving full payloads; traces stored before the change read unchanged (FR-008)

**Scale/Scope**: loops of hundreds of calls per trace; stores of tens of GB

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Principle | Status | How |
|---|---|---|
| I Assignment-driven | N/A | No new automation; archiving extends the existing maintenance cycle. |
| II Fail-closed | Pass | A failed archive write keeps the batch (FR-013); enabling archiving without object storage is refused (FR-015). |
| III Security | Pass | Store-size and archive settings behind `require_admin`; archive prefix outside `traces/` so it can carry stricter bucket policy (R7). |
| IV Multi-replica | Pass | Purge and archive run under the existing scheduler tick lock; archive object keys are deterministic per batch, so a retry overwrites, never duplicates (R7). |
| V Migrations | Pass | One migration: three `platform_settings` columns with constant server defaults (metadata-only). No change to trace tables. |
| VI Tests | Pass | Unit tests for the chain and rebuild; integration tests for purge-with-archive on Postgres + MinIO; E2E for the viewer and settings. |
| VII Rationale comments | Pass | Chain invariants and archive ordering get "why" comments. |
| VIII Shared utilities | Pass | One rebuild module used by every reader (R3); continuation and empty-retry spans move onto the same chain (R2). |
| IX TanStack Query | Pass | New hooks in `useSettingsApi.ts` and `useTraceApi.ts`. |
| X Design system | Pass | Archive toggle uses `Switch`; hints use `Tip`. |
| XI Writing | Pass | Artifacts cite FR/R ids. |
| XII Generic | Pass | Chains are keyed by observation kind and structure, never by agent, tool or model name. |

## Project Structure

### Documentation (this feature)

```text
specs/034-trace-storage-growth/
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/
│   ├── span-input-format.md
│   ├── trace-api.md
│   ├── observability-settings-api.md
│   └── archive-format.md
└── tasks.md            # /speckit-tasks
```

### Source Code

```text
backend/app/
├── services/
│   ├── langfuse_tracing.py           # chain + registry on the root ctx; Langfuse/local payload split
│   ├── tracing/
│   │   ├── prompt_chain.py           # NEW: delta encode + rebuild (R1, R3)
│   │   ├── background_run.py         # checkpoint the prompt registry (R4)
│   │   ├── read_store.py             # get_generation_inputs (R3); ClickHouse table_sizes (R5)
│   │   ├── store_size.py             # NEW: PG + ClickHouse size readout (R5)
│   │   └── trace_archive.py          # NEW: archive batch writer + archive retention sweep (R7)
│   ├── trace_storage.py              # archive step before DELETE in both purges
│   ├── builtin_tools/traces.py       # get_trace_payload rebuilds
│   ├── evaluation/training/trajectories.py  # rebuild instead of "last llm_call"
│   ├── evaluation_engine.py          # judge resolves offloaded tool outputs (US2)
│   ├── storage_report.py             # latest whole-store report, for offloaded bytes
│   └── file_storage.py               # copy helper
├── tools/agent_loop.py               # pass chain key; count the retry prefix after compaction
├── api/v1/traces.py                  # rebuilt payload, export manifest
├── api/v1/settings.py                # storage readout, archive settings
├── core/config.py                    # object-storage-aware offload default (R5)
├── models/platform_settings.py       # archive columns
└── alembic/versions/                 # one migration

frontend/src/
├── components/traces/span-inspector.tsx   # earlier-messages marker + "Show full prompt"
├── hooks/api/useTraceApi.ts
├── hooks/api/useSettingsApi.ts
└── pages/settings/ObservabilitySection.tsx

docs/docs/deployment/monitoring.md
```

**Structure Decision**: existing backend + frontend layout; three new backend modules under `services/tracing/`, everything else edits in place.

## Delivery order

1. US1 (P1): `prompt_chain.py`, write path, rebuild readers, viewer. Ships alone.
2. US2 + US3 (P2): offload default, store-size readout.
3. US4 (P3): documentation, including the US1–US3 behaviour.
4. US5 (P4): archive settings, migration, purge step, retention sweep.

## Complexity Tracking

None.
