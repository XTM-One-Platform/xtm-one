---

description: "Task list for Bounded Trace Storage Growth"
---

# Tasks: Bounded Trace Storage Growth

**Input**: `specs/034-trace-storage-growth/` — [plan.md](plan.md), [spec.md](spec.md), [research.md](research.md), [data-model.md](data-model.md), [contracts/](contracts/)

**Tests**: required for every backend change (Principle VI). Write each story's tests first and run them red before implementing.

Paths: backend code under `backend/app/`, backend tests flat in `backend/tests/`, frontend under `frontend/src/`, E2E in `frontend/tests_e2e/`.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: parallelisable (different files, no dependency on an unfinished task)
- **[Story]**: US1–US5 from spec.md

---

## Phase 1: Setup

- [X] T001 Record the SC-001 baseline: run a 20-call and a 50-call agent loop on `main` per quickstart.md §1 and write the `llm_call` input byte totals into `specs/034-trace-storage-growth/quickstart.md` under a "Baseline" line

---

## Phase 2: Foundational

**Purpose**: the format-2 encoder/decoder every US1 reader and writer shares (R1–R3).

- [X] T002 [P] Write failing unit tests in `backend/tests/test_prompt_chain.py` for `encode_generation_input` and `rebuild_input`: first call full; appended messages give delta with `prior_message_count`; in-place edit at index *i* gives `prior_message_count = i`; system messages become `content_ref`; tools become `tools_ref`; identical system prompt/tool list registered once; rebuild over a 5-span chain equals the original prompt; missing base span or registry entry gives `earlier_context_unavailable: true`; a span without `format` is returned unchanged (contracts/span-input-format.md)
- [X] T003 Create `backend/app/services/tracing/prompt_chain.py` with `normalise_messages` (serialize + `_to_jsonable`, system content → registry ref), `encode_generation_input(chain_state, registry, messages, tools, span_id)` (longest common prefix, R1), and `async rebuild_input(trace_input, span_inputs, span_id, resolve)` (walk `base_span_id`, resolve each offloaded member once, inline registry refs); make T002 pass. Add a "why" comment on the LCP invariant (Principle VII)

**Checkpoint**: encoder and rebuild exist and are tested in isolation.

---

## Phase 3: User Story 1 — Only new messages per call (P1) 🎯 MVP

**Goal**: model-call spans store deltas; every reader shows the full prompt.

**Independent Test**: quickstart.md §1 and §2.

### Tests for User Story 1

- [X] T004 [P] [US1] Failing tests in `backend/tests/test_trace_generation_format2.py`: a 3-iteration loop through `start_llm_generation` stores format-2 inputs chained by `base_span_id`; the trace input carries `prompt_registry`; the Langfuse SDK still receives the full messages; continuation and empty-retry spans join the `agent_loop` chain; a direct one-shot generation stores full messages with refs and no chain
- [X] T005 [P] [US1] Failing test in `backend/tests/test_trace_generation_format2.py`: an empty-response retry after `_compact_for_empty_recovery` rebuilds to the compacted prompt actually sent (regression for the stale capture at `tools/agent_loop.py` 14012/14875)
- [X] T006 [P] [US1] Failing tests in `backend/tests/test_background_run_lost_trace.py`: the lost-run trace input contains the `prompt_registry` entries checkpointed with its spans; a delta whose base was trimmed rebuilds with `earlier_context_unavailable` (FR-003b)
- [X] T007 [P] [US1] Failing tests in `backend/tests/test_trace_generation_format2.py`: a resumed turn's trace has no span referencing the cut trace, and its first `llm_call` has no `prior_message_count` (FR-003a)
- [X] T008 [P] [US1] Failing API tests in `backend/tests/test_trace_span_payload_rebuild.py`: `GET …/spans/{id}/payload?field=input&rebuild=true` returns the rebuilt input, resolves an offloaded chain member, ignores `rebuild` on pre-change spans; export bundle `spans.json` has `rebuilt_input` for format-2 spans (contracts/trace-api.md)
- [X] T009 [P] [US1] Failing tests in `backend/tests/test_builtin_trace_tools_rebuild.py`: `get_trace_payload` returns the rebuilt input; `inspect_my_traces` previews include `prior_message_count`
- [X] T010 [P] [US1] Failing test in `backend/tests/test_training_trajectories.py`: `load_trajectory` on a format-2 trace returns the full transcript, identical to the same trace stored before the change

### Implementation for User Story 1

- [X] T011 [US1] In `backend/app/services/langfuse_tracing.py`: add `prompt_chains` and `prompt_registry` to the root ctx; give `_start_child_observation` a separate `local_input` so Langfuse keeps the full payload (R4); route `start_llm_generation`, `start_direct_generation`, `start_activation_gate_generation`, `start_continuation_generation` and `start_empty_response_retry_generation` through `encode_generation_input` with a `chain` argument (`"agent_loop"` or `None`); merge `prompt_registry` into the trace input in `end_trace` next to `_input_with_tool_schemas`; continuation and empty-retry keep `delta_messages` / `prior_message_count` for Langfuse only (T004)
- [X] T012 [US1] In `backend/app/tools/agent_loop.py`: pass `chain="agent_loop"` at the `start_llm_generation` calls (13761, 14328), the forced-answer calls (19167, 19362) and the continuation/empty-retry calls (10118, 14041, 14907); count the Langfuse retry prefix after compaction instead of the `_prior_msg_count` captures (T005)
- [X] T013 [US1] In `backend/app/services/tracing/background_run.py`: checkpoint new `prompt_registry` entries in `SpanRecorder` under the task key and merge them into the lost-run trace input in `build_lost_run_trace` (T006)
- [X] T014 [US1] Verify `backend/app/services/cut_turn_resume.py` and `services/parent_wake.py` open the resume under a fresh root ctx with empty chain state; fix if T007 fails
- [X] T015 [US1] In `backend/app/api/v1/traces.py`: add `rebuild` to the span payload endpoint (`:2199`) calling `rebuild_stored_span` with `TraceReadStore.get_generation_inputs` (model-call inputs only, Postgres and ClickHouse); add `rebuilt_input` in `_write_trace_bundle_entry` (`:708`) for format-2 spans (T008)
- [X] T016 [P] [US1] In `backend/app/services/builtin_tools/traces.py`: rebuild in `get_trace_payload` (`_payload_page`, `:2094`) and add `prior_message_count` to `_span_summary` (`:1153`) (T009)
- [X] T017 [P] [US1] In `backend/app/services/evaluation/training/trajectories.py` (`:333-365`): load the last generation via `rebuild_input` instead of reading its stored `messages` (T010)
- [X] T018 [P] [US1] In `frontend/src/hooks/api/useTraceApi.ts`: add a `rebuild` option to `useSpanPayload` (query key includes it)
- [X] T019 [US1] In `frontend/src/components/traces/span-inspector.tsx`: for inputs with `prior_message_count`, show an "N earlier messages" row and a **Show full prompt** button that loads the rebuilt input through T018 and feeds `effectiveInput`; render `content_ref` / `tools_ref` as "stored once per trace" until loaded; show the `earlier_context_unavailable` notice; use `Tip`, not `title`
- [ ] T020 [US1] E2E in `frontend/tests_e2e/trace-full-prompt.spec.ts`: open a late `llm_call`, see the earlier-messages row, click **Show full prompt**, see the system prompt and the first user message
- [X] T021 [US1] Measure SC-001/SC-002 against the T001 baseline and record the result next to it in `specs/034-trace-storage-growth/quickstart.md`; if below 80 %, find which in-place edit resets the prefix and open a follow-up issue rather than widening the scope

**Checkpoint**: US1 ships alone.

---

## Phase 4: User Story 2 — Large payloads leave the database (P2)

**Goal**: 64 KiB offload default with object storage (FR-009).

**Independent Test**: quickstart.md §3.

- [X] T022 [P] [US2] Failing tests in `backend/tests/test_trace_payload_offload.py`: with object storage configured and no env override the threshold is 65,536; an explicit value wins; without object storage it stays 1 MiB; `object_storage_configured` true for `S3_SECRET_KEY` set or `S3_USE_AWS_ROLE`
- [X] T023 [US2] In `backend/app/core/config.py`: add the `object_storage_configured` property (R5) and, in `_apply_mode_defaults` (`:4505`), lower the default when it holds and the field is not in `model_fields_set`; update the comment at `:1509-1521`
- [X] T024 [US2] Confirm every reader listed in research.md "Findings" resolves offload envelopes (US2 scenario 4). Result: the judge's tool-call context read raw outputs (fixed, `backend/tests/test_evaluation_tool_calls_offloaded.py`)

**Checkpoint**: US2 works with or without US1.

---

## Phase 5: User Story 3 — Store size in Settings (P2)

**Goal**: admin-only size readout and steady-state estimate (FR-010).

**Independent Test**: quickstart.md §4.

- [X] T025 [P] [US3] Failing integration tests (`@pytest.mark.integration`) in `backend/tests/test_trace_store_size.py`: PostgreSQL bytes match `pg_total_relation_size` within 5 %; estimate null below 7 days of history and `bytes ÷ history_days × retention` above; offloaded bytes from the latest storage report or null
- [X] T026 [P] [US3] Failing tests in `backend/tests/test_settings_observability.py`: `GET /settings/observability/storage` returns the contract shape for admins, `403` for others, `503` when the store is unreachable
- [X] T027 [P] [US3] Failing test in `backend/tests/test_clickhouse_read_store.py`: the ClickHouse size query reads `system.parts` (active parts, rows, bytes_on_disk) for both tables
- [X] T028 [US3] Create `backend/app/services/tracing/store_size.py` with the PostgreSQL and ClickHouse readouts and the estimate (R5, data-model.md "Store size report") (T025, T027)
- [X] T029 [US3] Add `GET /settings/observability/storage` with `require_admin` and its response schema in `backend/app/api/v1/settings.py` (contracts/observability-settings-api.md) (T026)
- [X] T030 [P] [US3] Add `TraceStoreSize` to `frontend/src/types/index.ts` and `useTraceStoreSize` (`REFETCH_INTERVAL_SLOW`) to `frontend/src/hooks/api/useSettingsApi.ts`
- [X] T031 [US3] Show the readout in `frontend/src/pages/settings/ObservabilitySection.tsx` next to the retention field: rows, sizes, offloaded bytes with measured-at, and the estimate labelled as an estimate or the "not enough history" note
- [ ] T032 [US3] E2E in `frontend/tests_e2e/trace-contract.spec.ts`: the storage endpoint returns what the readout renders (the render itself: `ObservabilitySection.test.tsx`)

**Checkpoint**: US3 works with or without US1/US2.

---

## Phase 6: User Story 4 — Sizing and reclaim documentation (P3)

**Goal**: FR-011.

**Independent Test**: an operator estimates steady state and reclaims disk from the doc alone.

- [X] T033 [US4] In `docs/docs/deployment/monitoring.md` "Trace payload storage" and "Trace retention": the sizing rule and where to read it (US3), what payload storage off saves, the new 64 KiB default (US2), model-call deltas (US1), that deleting rows does not shrink PostgreSQL files and `pg_repack` / `VACUUM FULL` reclaim them, the 31-days-per-cycle purge limit, and instant-read vs restore-required storage classes for `traces/`

---

## Phase 7: User Story 5 — Archive instead of delete (P4, opt-in)

**Goal**: FR-012–FR-015.

**Independent Test**: quickstart.md §5.

### Tests for User Story 5

- [ ] T034 [P] [US5] Run `backend/tests/test_migration_integrity.py` after adding the migration (T039) and confirm it checks single head, idempotent re-run and downgrade for it; add a case there if it does not pick new migrations up automatically
- [X] T035 [P] [US5] Failing tests in `backend/tests/test_settings_observability.py`: archive fields round-trip; enabling without object storage → `422`; prefix under `traces/` or without trailing `/` → `422`; retention bounds 1–3650; changes audited
- [ ] T036 [P] [US5] Failing integration tests in `backend/tests/test_trace_archive.py` (Postgres + MinIO): an expired batch spanning two days writes two parts at `<prefix>YYYY/MM/DD/part-<hash>.jsonl.gz` with trace/span/score lines grouped per trace; offloaded payloads copied under `payloads/`; rows and `traces/` objects deleted only afterwards; a failed upload keeps rows and objects and stops the run; a retry rewrites the same key; archiving off behaves as today
- [X] T037 [P] [US5] Failing test in `backend/tests/test_trace_archive.py`: the retention sweep deletes day folders older than `trace_archive_retention_days` and keeps younger ones
- [X] T038 [P] [US5] Failing test in `backend/tests/test_clickhouse_trace_retention.py`: the ClickHouse purge archives the window before `ALTER … DELETE` and skips the delete on archive failure

### Implementation for User Story 5

- [X] T039 [US5] Add `trace_archive_enabled`, `trace_archive_prefix`, `trace_archive_retention_days` to `backend/app/models/platform_settings.py` and a migration in `backend/alembic/versions/` (constant server defaults, `IF NOT EXISTS`, lock-safe helpers, downgrade) (T034)
- [X] T040 [US5] Extend `ObservabilityConfigResponse` / `ObservabilityConfigUpdate` and the PUT validation in `backend/app/api/v1/settings.py` (contracts/observability-settings-api.md) (T035)
- [X] T041 [P] [US5] Add `copy(source_key, dest_key)` to `backend/app/services/file_storage.py` using the MinIO client's server-side copy
- [X] T042 [US5] Create `backend/app/services/tracing/trace_archive.py`: `archive_batch(rows_by_day, offloaded_names)` writing parts per contracts/archive-format.md with deterministic keys and copying payloads, raising on any failure; `sweep_archive_retention(prefix, days)` (T036, T037)
- [X] T043 [US5] In `backend/app/services/trace_storage.py` `purge_expired_traces`: when archiving is on, read the batch's trace/span/score rows and call `archive_batch` before the `DELETE` (`:384`); on failure log the batch and return without deleting it. Comment why the order matters (Principle VII) (T036)
- [X] T044 [US5] In `purge_expired_clickhouse_traces` (`backend/app/services/trace_storage.py:581`): archive the window before `ALTER … DELETE`, same failure rule (T038)
- [X] T045 [US5] Call `sweep_archive_retention` from `_run_trace_storage_maintenance` in `backend/app/services/autonomous.py` (`:3554` purge block) when archiving is on
- [X] T046 [P] [US5] Add the archive fields to `ObservabilityConfig` in `frontend/src/types/index.ts`
- [X] T047 [US5] In `frontend/src/pages/settings/ObservabilitySection.tsx`: archive `Switch` (disabled with a `Tip` when object storage is not configured), prefix and retention inputs, and the personal-data notice (FR-015). Done with the switch's helper line saying why instead of a `Tip`: a disabled control shows no tooltip on touch
- [X] T048 [US5] Document archiving in `docs/docs/deployment/monitoring.md`: opt-in, personal data kept for the archive retention, file format and DuckDB example, server-side encryption and a stricter policy on the prefix, deep-archive lifecycle allowed on the archive prefix only, and the ClickHouse 7-day TTL backstop limit (R7)

---

## Phase 8: Polish

- [ ] T049 Run `cd backend && ruff check app/` and `cd frontend && yarn check`
- [ ] T050 Run the full backend suite (`-n 4`, after checking no other session holds the host) and the trace E2E specs
- [ ] T051 Walk quickstart.md §1–§5 on the dev stack
- [ ] T052 Run `/code-review` on the diff and fix the real findings before the first push

---

## Dependencies & Execution Order

- Phase 1 → Phase 2 → US1. US2, US3, US5 depend only on Phase 1 and can start in parallel with US1; US4 (T033) waits for US1–US3 so it documents shipped behaviour; T048 waits for US5.
- Within a story: tests first and red, then implementation in task order.
- T011 before T012–T015; T018 before T019; T039 before T040, T043–T045; T041 before T042.

## Parallel Examples

```text
US1 tests:   T004, T005, T006, T007, T008, T009, T010
US1 readers: T016, T017, T018 (after T011)
US3:         T025, T026, T027, then T028 ∥ T030
US5 tests:   T034, T035, T036, T037, T038
```

## Implementation Strategy

1. MVP: Phases 1–3 (US1). Stop at the checkpoint, measure (T021), ship.
2. US2 and US3 together: small, independent, immediately useful to operators.
3. US4 documents 1–3.
4. US5 last, as its own PR if the review load warrants it.
