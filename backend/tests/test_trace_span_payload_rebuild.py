"""The trace API hands back the full prompt of a format-2 model call (#1535)."""

from __future__ import annotations

import json
import uuid
import zipfile
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace

from app.api.v1 import traces as traces_api
from app.services.tracing import payload_offload
from app.services.tracing import prompt_chain as pc
from tests.test_traces_api import _client, _FakeDb, _trace_obj, _user

PROMPTS = [
    [{"role": "system", "content": "S"}, {"role": "user", "content": "q1"}],
    [{"role": "system", "content": "S"}, {"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
]


def _span(trace_id, stored, **overrides):
    values = {
        "id": uuid.uuid4(),
        "trace_id": trace_id,
        "parent_span_id": None,
        "type": "GENERATION",
        "name": "llm_call",
        "model": "m",
        "model_parameters": None,
        "input": stored,
        "output": {},
        "metadata_json": {},
        "level": "DEFAULT",
        "status_message": None,
        "started_at": datetime.now(UTC),
        "ended_at": None,
        "duration_ms": 1.0,
        "time_to_first_token": None,
        "input_tokens": None,
        "output_tokens": None,
        "input_cost": None,
        "output_cost": None,
        "total_cost": None,
        "usage_details": None,
        "tool_call_id": None,
        "tool_arguments": None,
        "stop_reason": None,
        "position": 0,
        "created_at": datetime.now(UTC),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _chained_trace(user_id):
    trace = _trace_obj(user_id=user_id)
    registry: dict = {}
    chains: dict = {}
    spans = []
    for position, prompt in enumerate(PROMPTS, start=1):
        span_id = uuid.uuid4()
        stored = pc.encode_generation_input(
            {"messages": prompt}, registry=registry, chains=chains, chain=pc.AGENT_LOOP_CHAIN, span_id=str(span_id)
        )
        spans.append(_span(trace.id, stored, id=span_id, position=position))
    trace.input = {pc.REGISTRY_KEY: registry}
    return trace, spans


class _Store:
    provider = "postgres"

    def __init__(self, trace, spans):
        self.trace, self.spans = trace, spans
        self.generation_input_reads = 0

    async def get_trace_detail(self, *_args, **_kwargs):
        return self.trace, "Agent", None, None

    async def get_trace_spans(self, *_args, **_kwargs):
        return list(self.spans)

    async def get_generation_inputs(self, *_args, **_kwargs):
        self.generation_input_reads += 1
        return {str(span.id): span.input for span in self.spans if span.type == "GENERATION"}

    async def get_trace_span(self, *_args, span_id=None, **_kwargs):
        return next(span for span in self.spans if span.id == span_id)

    async def get_trace_scores(self, *_args, **_kwargs):
        return []


def _no_groups(monkeypatch):
    async def _groups(_db, _user_id):
        return []

    monkeypatch.setattr(traces_api, "get_user_group_ids", _groups)


def _get_input(trace, span, store, user, query="&rebuild=true"):
    with _client(_FakeDb(), user, trace_store=store) as client:
        return client.get(f"/api/v1/traces/{trace.id}/spans/{span.id}/payload?field=input{query}")


def test_rebuild_returns_the_whole_prompt(monkeypatch):
    _no_groups(monkeypatch)
    admin = _user(is_admin=True)
    trace, spans = _chained_trace(admin.id)

    resp = _get_input(trace, spans[1], _Store(trace, spans), admin)

    assert resp.status_code == 200
    value = resp.json()["value"]
    assert value["messages"] == PROMPTS[1]
    assert value["rebuilt"] is True
    assert value["earlier_context_unavailable"] is False


def test_rebuild_reads_only_the_model_call_inputs(monkeypatch):
    _no_groups(monkeypatch)
    admin = _user(is_admin=True)
    trace, spans = _chained_trace(admin.id)
    store = _Store(trace, spans)

    async def _whole_rows(*_args, **_kwargs):
        raise AssertionError("whole span rows loaded")

    store.get_trace_spans = _whole_rows

    resp = _get_input(trace, spans[1], store, admin)

    assert resp.json()["value"]["messages"] == PROMPTS[1]
    assert store.generation_input_reads == 1


def test_an_offloaded_tool_input_is_downloaded_once(monkeypatch):
    _no_groups(monkeypatch)
    admin = _user(is_admin=True)
    trace = _trace_obj(user_id=admin.id)
    envelope = {"__xtm_offload__": 1, "object_name": "traces/x/tool.json", "size_bytes": 99, "preview": "…"}
    tool_span = _span(trace.id, envelope, type="TOOL", name="search")
    generation = _span(trace.id, envelope, id=uuid.uuid4())
    downloads = []

    async def _fake_resolve(value):
        downloads.append(value)
        return {"query": "x"}

    monkeypatch.setattr(payload_offload, "resolve_payload", _fake_resolve)
    monkeypatch.setattr(traces_api, "resolve_payload", _fake_resolve)
    store = _Store(trace, [tool_span, generation])

    for span in (tool_span, generation):
        downloads.clear()
        resp = _get_input(trace, span, store, admin)
        assert resp.json()["value"] == {"query": "x"}
        assert resp.json()["offloaded"] is True
        assert len(downloads) == 1
    assert store.generation_input_reads == 0


def test_without_rebuild_the_stored_delta_comes_back(monkeypatch):
    _no_groups(monkeypatch)
    admin = _user(is_admin=True)
    trace, spans = _chained_trace(admin.id)

    resp = _get_input(trace, spans[1], _Store(trace, spans), admin, query="")

    assert resp.json()["value"]["prior_message_count"] == 2


def test_rebuild_is_ignored_on_a_span_stored_before_the_change(monkeypatch):
    _no_groups(monkeypatch)
    admin = _user(is_admin=True)
    trace = _trace_obj(user_id=admin.id)
    old = {"messages": [{"role": "user", "content": "old"}], "system_prompt": "S"}
    span = _span(trace.id, old)

    resp = _get_input(trace, span, _Store(trace, [span]), admin)

    assert resp.json()["value"] == old


def test_rebuild_resolves_an_offloaded_chain_member(monkeypatch):
    _no_groups(monkeypatch)
    admin = _user(is_admin=True)
    trace, spans = _chained_trace(admin.id)
    envelope = {"__xtm_offload__": 1, "object_name": "traces/x/first.json", "size_bytes": 99, "preview": "…"}
    first_input = spans[0].input
    spans[0].input = envelope

    async def _fake_resolve(value):
        return first_input if value == envelope else value

    monkeypatch.setattr(payload_offload, "resolve_payload", _fake_resolve)

    resp = _get_input(trace, spans[1], _Store(trace, spans), admin)

    assert resp.json()["value"]["messages"] == PROMPTS[1]


def test_export_bundle_carries_the_rebuilt_inputs(monkeypatch):
    _no_groups(monkeypatch)
    admin = _user(is_admin=True)
    trace, spans = _chained_trace(admin.id)

    with _client(_FakeDb(), admin, trace_store=_Store(trace, spans)) as client:
        resp = client.get(f"/api/v1/traces/{trace.id}/export-bundle")

    assert resp.status_code == 200
    with zipfile.ZipFile(BytesIO(resp.content)) as zf:
        exported = json.loads(zf.read(f"traces/0001-{trace.id}/spans.json"))
    by_id = {item["id"]: item for item in exported}
    assert by_id[str(spans[1].id)]["rebuilt_input"]["messages"] == PROMPTS[1]
    assert by_id[str(spans[0].id)]["rebuilt_input"]["messages"] == PROMPTS[0]
    assert "rebuilt_input" not in by_id[f"t-{trace.id}"]


def test_export_skips_a_trace_stored_before_the_change(monkeypatch):
    _no_groups(monkeypatch)
    admin = _user(is_admin=True)
    trace = _trace_obj(user_id=admin.id)
    envelope = {"__xtm_offload__": 1, "object_name": "traces/x/old.json", "size_bytes": 99, "preview": "…"}
    span = _span(trace.id, envelope)
    downloads = []

    async def _fake_resolve(value):
        downloads.append(value)
        return value

    monkeypatch.setattr(payload_offload, "resolve_payload", _fake_resolve)

    with _client(_FakeDb(), admin, trace_store=_Store(trace, [span])) as client:
        resp = client.get(f"/api/v1/traces/{trace.id}/export-bundle")

    assert resp.status_code == 200
    assert envelope not in downloads
