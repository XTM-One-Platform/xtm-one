"""The judge reads an offloaded tool output in full, not its pointer (#1535, US2)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.services import evaluation_engine
from app.services.tracing import payload_offload


class _Rows:
    def __init__(self, spans):
        self._spans = spans

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self._spans))


class _Db:
    def __init__(self, spans):
        self._spans = spans

    async def execute(self, _statement):
        return _Rows(self._spans)


async def test_an_offloaded_tool_output_reaches_the_judge_in_full(monkeypatch):
    trace_id = uuid.uuid4()
    envelope = {"__xtm_offload__": 1, "object_name": "traces/x/out.json", "size_bytes": 99, "preview": "…"}
    span = SimpleNamespace(trace_id=trace_id, position=0, name="search", duration_ms=1, output=envelope)

    async def _fake_resolve(value):
        return {"hits": ["full result"]} if value == envelope else value

    monkeypatch.setattr(payload_offload, "resolve_payload", _fake_resolve)

    calls = await evaluation_engine._load_tool_calls_from_trace_ids(_Db([span]), [str(trace_id)])

    assert calls[0]["tool_output"] == '{"hits": ["full result"]}'
