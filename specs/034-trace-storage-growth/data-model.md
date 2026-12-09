# Data Model: Bounded Trace Storage Growth

No trace-table schema change: new shapes live inside the existing JSONB / JSON `input` columns. One migration adds archive settings.

## Model-call span input (`llm_spans.input`)

Format in [contracts/span-input-format.md](contracts/span-input-format.md).

| Field | Type | Rule |
|---|---|---|
| `messages` | list | Messages from index `prior_message_count` on (R1). System messages carry `content_ref` instead of `content`. |
| `prior_message_count` | int ≥ 0 | Present on chained spans; absent or `0` means `messages` is complete. |
| `base_span_id` | span id | The previous span of the chain, same trace. Required when `prior_message_count > 0`. |
| `system_prompt_ref` | sha256 hex | Replaces a top-level `system_prompt`; key into `prompt_registry`. |
| `tools_ref` | sha256 hex | Replaces `tools`; key into the trace's `prompt_registry`. |
| `format` | `2` | Marks the new shape; absent on traces stored before the change (FR-008). |

Invariant: rebuilding `base_span_id` then taking its first `prior_message_count` messages and appending `messages` yields the prompt the model received (FR-005).

## Prompt registry (`llm_traces.input.prompt_registry`)

Map sha256 → `{"kind": "system_prompt" | "tool_list", "value": ...}`. Written once per distinct value per trace (FR-002). Every `content_ref` / `tools_ref` in the trace's spans resolves here (FR-003a). Checkpointed with background-run spans (FR-003b).

## Root-context state (in memory, not stored)

| Key | Content |
|---|---|
| `local_prompt_chains` | chain key → `{span_id, messages}` (normalised) of the last call |
| `local_prompt_registry` | as above, accumulated during the turn |

## Platform settings (`platform_settings`, new columns)

| Column | Type | Default | Validation |
|---|---|---|---|
| `trace_archive_enabled` | bool | `false` | turning it on is refused unless object storage is configured (FR-015) |
| `trace_archive_prefix` | str | `trace-archive/` | non-empty, ends with `/`, not under `traces/` |
| `trace_archive_retention_days` | int | `365` | 1–3650; counted from when a trace leaves the live store |
| `trace_archive_previous_prefixes` | list of str | `[]` | Set on a prefix change; each is still swept until it ages out |

## Store size report (computed, not stored)

| Field | Type |
|---|---|
| `backend` | `postgres` \| `clickhouse` (the read store) |
| `tables` | list of `{store, name, rows_estimate, bytes, steady_state_bytes_estimate}`: PostgreSQL always (ClickHouse mode mirrors writes), plus ClickHouse in ClickHouse mode |
| `offloaded_bytes` | int \| null: `traces` category of the latest whole-store storage report, null when none is kept |
| `offloaded_measured_at` | datetime \| null |
| `history_days` | int |
| `retention_days` | int |
| `steady_state_bytes_estimate` | int \| null: PostgreSQL trace tables at a full retention window; null when `history_days` < 7 |
