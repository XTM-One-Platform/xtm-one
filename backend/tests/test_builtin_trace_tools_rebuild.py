"""Agent trace tools read the prompt a format-2 model call received (#1535)."""

from __future__ import annotations

import json
import uuid

from app.services.builtin_tools import traces as traces_module
from app.services.tracing import prompt_chain as pc
from tests.test_trace_builtin_tools import (_call_payload_tool, _fake_span,
                                            _fake_trace,
                                            _install_payload_fixtures)

PROMPTS = [
    [{"role": "system", "content": "S"}, {"role": "user", "content": "q1"}],
    [{"role": "system", "content": "S"}, {"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}],
]


class _ChainStore:
    def __init__(self, trace, spans):
        self._trace, self._spans = trace, spans
        self.generation_input_reads = 0

    async def get_trace_detail(self, _db, **_kwargs):
        return self._trace, None, None, None

    async def get_trace_span(self, _db, *, span_id=None, **_kwargs):
        return next(span for span in self._spans if span.id == span_id)

    async def get_trace_spans(self, _db, **_kwargs):
        raise AssertionError("whole span rows loaded")

    async def get_generation_inputs(self, _db, **_kwargs):
        self.generation_input_reads += 1
        return {str(span.id): span.input for span in self._spans}


def _chain(agent_id):
    registry: dict = {}
    chains: dict = {}
    trace = _fake_trace(agent_id)
    spans = []
    for prompt in PROMPTS:
        span_id = uuid.uuid4()
        stored = pc.encode_generation_input(
            {"messages": prompt}, registry=registry, chains=chains, chain=pc.AGENT_LOOP_CHAIN, span_id=str(span_id)
        )
        spans.append(_fake_span(id=span_id, trace_id=trace.id, type="GENERATION", name="llm_call", input=stored))
    trace.input = {pc.REGISTRY_KEY: registry}
    return trace, spans


async def test_get_trace_payload_returns_the_full_prompt(monkeypatch):
    agent_id = str(uuid.uuid4())
    trace, spans = _chain(agent_id)
    _install_payload_fixtures(monkeypatch, trace=trace, span=spans[1])
    monkeypatch.setattr(traces_module, "build_trace_read_store", lambda: _ChainStore(trace, spans))
    _defs, executor = traces_module.build_trace_tools(db=object(), user_id=str(uuid.uuid4()), agent_id=agent_id)

    result = await _call_payload_tool(
        executor, trace_id=str(trace.id), span_id=str(spans[1].id), field="input", max_chars=40_000
    )

    page = json.loads(result.content)
    value = json.loads(page["content"])
    assert value["messages"] == PROMPTS[1]


async def test_paging_the_full_prompt_rebuilds_it_once(monkeypatch):
    agent_id = str(uuid.uuid4())
    trace, spans = _chain(agent_id)
    _install_payload_fixtures(monkeypatch, trace=trace, span=spans[1])
    store = _ChainStore(trace, spans)
    monkeypatch.setattr(traces_module, "build_trace_read_store", lambda: store)
    _defs, executor = traces_module.build_trace_tools(db=object(), user_id=str(uuid.uuid4()), agent_id=agent_id)

    pages = []
    offset = 0
    while offset is not None:
        result = await _call_payload_tool(
            executor, trace_id=str(trace.id), span_id=str(spans[1].id), field="input", max_chars=40, offset=offset
        )
        page = json.loads(result.content)
        pages.append(page["content"])
        offset = page.get("next_offset")

    assert json.loads("".join(pages))["messages"] == PROMPTS[1]
    assert store.generation_input_reads == 1


def test_a_delta_span_summary_says_how_many_messages_came_before():
    _trace, spans = _chain(str(uuid.uuid4()))

    assert traces_module._span_summary(spans[1])["prior_message_count"] == 2
    assert "prior_message_count" not in traces_module._span_summary(spans[0])


def test_an_offloaded_delta_span_summary_keeps_the_count():
    _trace, spans = _chain(str(uuid.uuid4()))
    preview = json.dumps(spans[1].input)[:60]
    spans[1].input = {"__xtm_offload__": 1, "object_name": "o", "size_bytes": 99, "preview": preview}

    assert traces_module._span_summary(spans[1])["prior_message_count"] == 2
