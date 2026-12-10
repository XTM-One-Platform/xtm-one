# Contract: Trace API changes

All existing auth and visibility rules apply unchanged.

## `GET /api/v1/traces/{trace_id}/spans` and session explorer

Unchanged shape. Format-2 spans return their stored delta; `input.prior_message_count` tells the viewer earlier messages exist.

## `GET /api/v1/traces/{trace_id}/spans/{span_id}/payload?field=input&rebuild=true`

New `rebuild` query flag (default `false`, today's behaviour). With `true` on a format-2 generation span, `value` is the rebuilt input ([span-input-format.md](span-input-format.md)), offloaded chain members resolved. On any other span `rebuild` is ignored, and an offloaded input is still downloaded once.

| Case | Response |
|---|---|
| Chain complete | `200`, `value.rebuilt = true` |
| Base span or registry entry missing | `200`, `value.earlier_context_unavailable = true` |
| Offloaded chain member unreachable | `200`, same as missing |
| The span's own offloaded input unreachable | `502`, as today |

## Export bundle (`/export-bundle`, trace and session)

`spans.json` entries for format-2 spans gain `rebuilt_input` (FR-006). `trace.json` keeps `input.prompt_registry`.

## Agent tool `get_trace_payload`

Returns the rebuilt input for format-2 spans, rebuilt once and cached across pages. `inspect_*_traces` previews stay delta previews and add `prior_message_count`.
