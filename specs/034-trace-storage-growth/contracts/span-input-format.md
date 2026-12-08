# Contract: Model-call span input, format 2

Applies to every generation span (`llm_call`, continuation, empty-response retry, forced answer, direct and activation-gate generations). Fields in [data-model.md](../data-model.md).

## Example: third call of a loop

Trace input:

```json
{
  "prompt_registry": {
    "9f2c…": {"kind": "system_prompt", "value": "You are …"},
    "41ab…": {"kind": "tool_list", "value": [{"name": "search", "description": "…"}]}
  }
}
```

Span 1 (`llm_call`, first of the chain):

```json
{"format": 2, "messages": [{"role": "system", "content_ref": "9f2c…"}, {"role": "user", "content": "Find X"}], "tools_ref": "41ab…"}
```

Span 3 (two messages appended since span 2):

```json
{"format": 2, "base_span_id": "<span 2 id>", "prior_message_count": 4,
 "messages": [{"role": "tool", "tool_call_id": "c2", "content": "…"}, {"role": "assistant", "content": "…"}],
 "tools_ref": "41ab…"}
```

## Rebuilt input

Returned by `rebuild_input` (R3) and by the API when a rebuilt input is requested:

```json
{"system_prompt": "You are …", "messages": [/* full list, system content inlined */], "tools": [/* list */],
 "rebuilt": true, "earlier_context_unavailable": false}
```

`earlier_context_unavailable: true` when a base span or registry entry is missing; `messages` then holds only what could be resolved.

## Compatibility

A span without `format` is a stored-before-the-change span and is returned unchanged. Continuation spans stored before the change keep their `delta_messages` / `prior_message_count` shape and are not rebuilt.
