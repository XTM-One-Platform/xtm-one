# Contract: Observability settings API changes

All endpoints require `require_admin`; others get `403` (US3 scenario 5).

## `GET /api/v1/settings/observability/storage` (new)

Returns the store size report ([data-model.md](../data-model.md)).

```json
{
  "backend": "postgres",
  "tables": [
    {"store": "postgres", "name": "llm_traces", "rows_estimate": 182000, "bytes": 1932735283, "steady_state_bytes_estimate": 4242589645},
    {"store": "postgres", "name": "llm_spans", "rows_estimate": 4100000, "bytes": 30064771072, "steady_state_bytes_estimate": 65995838938}
  ],
  "offloaded_bytes": 8589934592,
  "offloaded_measured_at": "2026-12-08T03:00:00Z",
  "history_days": 41,
  "retention_days": 90,
  "steady_state_bytes_estimate": 70238428584
}
```

Estimates are `bytes × retention_days ÷ history_days`, `null` when `history_days` < 7. Store unreachable: `503` with the existing store-health message.

## `GET` / `PUT /api/v1/settings/observability` (extended)

New fields on `ObservabilityConfigResponse` and `ObservabilityConfigUpdate`:

| Field | Type | PUT validation |
|---|---|---|
| `trace_archive_enabled` | bool | `true` without object storage → `422` "Archiving needs object storage (S3 settings)." |
| `trace_archive_prefix` | str | non-empty, ends with `/`, not under `traces/` → else `422` |
| `trace_archive_retention_days` | int | 1–3650 |
| `object_storage_configured` | bool | response only |

Changes are audited like the existing fields.
