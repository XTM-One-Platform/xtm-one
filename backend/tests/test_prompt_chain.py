"""Model-call spans store only what changed since the previous call (#1535).

A loop of N calls used to store N full prompts — O(N²) messages per trace.
These tests pin the format-2 encoding (longest common prefix against the
previous call of the chain, system prompts and tool lists by reference) and
the rebuild every reader goes through.
"""

from __future__ import annotations

import pytest

from app.services.tracing import prompt_chain as pc

SYSTEM = "You are a careful analyst."
TOOLS = [{"name": "search", "description": "Search the KB"}]


def _msgs(*contents: str) -> list[dict]:
    out = [{"role": "system", "content": SYSTEM}]
    for i, c in enumerate(contents):
        out.append({"role": "user" if i % 2 == 0 else "assistant", "content": c})
    return out


class _Recorder:
    """Encodes a sequence of calls the way the tracing layer does."""

    def __init__(self) -> None:
        self.registry: dict = {}
        self.chains: dict = {}
        self.spans: dict[str, dict] = {}

    def call(self, messages: list[dict], *, chain: str | None = pc.AGENT_LOOP_CHAIN, tools=TOOLS, **extra) -> str:
        span_id = f"s{len(self.spans) + 1}"
        payload = {"messages": messages, **({"tools": tools} if tools else {}), **extra}
        self.spans[span_id] = pc.encode_generation_input(
            payload, registry=self.registry, chains=self.chains, chain=chain, span_id=span_id
        )
        return span_id

    def trace_input(self) -> dict:
        return {"prompt_registry": self.registry}

    async def rebuild(self, span_id: str, resolve=None) -> dict | None:
        return await pc.rebuild_input(self.trace_input(), self.spans, span_id, resolve=resolve)


def test_first_call_stores_every_message_with_refs():
    rec = _Recorder()
    sid = rec.call(_msgs("Find X"))
    stored = rec.spans[sid]

    assert stored["format"] == pc.FORMAT
    assert "prior_message_count" not in stored
    assert len(stored["messages"]) == 2
    assert "content" not in stored["messages"][0]
    assert stored["messages"][0]["content_ref"] in rec.registry
    assert stored["tools_ref"] in rec.registry
    assert "tools" not in stored


def test_appended_messages_store_only_the_delta():
    rec = _Recorder()
    s1 = rec.call(_msgs("q1"))
    s2 = rec.call(_msgs("q1", "a1", "q2"))
    stored = rec.spans[s2]

    assert stored["prior_message_count"] == 2
    assert stored["base_span_id"] == s1
    assert [m["content"] for m in stored["messages"]] == ["a1", "q2"]


def test_in_place_edit_restarts_from_the_first_changed_message():
    rec = _Recorder()
    rec.call(_msgs("q1", "a1", "q2"))
    s2 = rec.call(_msgs("q1", "EDITED", "q2", "a2"))
    stored = rec.spans[s2]

    assert stored["prior_message_count"] == 2
    assert [m["content"] for m in stored["messages"]] == ["EDITED", "q2", "a2"]


def test_changed_system_prompt_is_one_new_registry_entry():
    rec = _Recorder()
    rec.call(_msgs("q1"))
    msgs = _msgs("q1", "a1")
    msgs[0] = {"role": "system", "content": "A new catalog."}
    s2 = rec.call(msgs)

    kinds = sorted(v["kind"] for v in rec.registry.values())
    assert kinds == ["system_prompt", "system_prompt", "tool_list"]
    assert rec.spans[s2].get("prior_message_count", 0) == 0


def test_identical_system_prompt_and_tools_are_registered_once():
    rec = _Recorder()
    for n in range(1, 6):
        rec.call(_msgs(*[f"m{i}" for i in range(n)]))

    assert len(rec.registry) == 2


def test_unchained_generation_stores_everything_and_does_not_move_the_chain():
    rec = _Recorder()
    s1 = rec.call(_msgs("q1"))
    side = rec.call([{"role": "user", "content": "summarise"}], chain=None)
    s3 = rec.call(_msgs("q1", "a1"))

    assert "prior_message_count" not in rec.spans[side]
    assert rec.spans[s3]["base_span_id"] == s1


def test_extra_keys_are_kept():
    rec = _Recorder()
    rec.call(_msgs("q1"))
    s2 = rec.call(_msgs("q1", "a1"), continuation_attempt=1)

    assert rec.spans[s2]["continuation_attempt"] == 1


def test_separate_system_prompt_field_becomes_a_ref():
    rec = _Recorder()
    sid = rec.call([{"role": "user", "content": "go"}], chain=None, tools=None, system_prompt=SYSTEM)

    assert "system_prompt" not in rec.spans[sid]
    assert rec.registry[rec.spans[sid]["system_prompt_ref"]]["value"] == SYSTEM


async def test_rebuild_over_a_five_call_chain_equals_each_prompt():
    rec = _Recorder()
    prompts = []
    contents: list[str] = []
    ids = []
    for i in range(5):
        contents += [f"q{i}", f"a{i}"]
        if i == 3:
            contents[1] = "edited a0"
        prompts.append(_msgs(*contents))
        ids.append(rec.call(prompts[-1]))

    for sid, prompt in zip(ids, prompts, strict=True):
        rebuilt = await rec.rebuild(sid)
        assert rebuilt["messages"] == prompt
        assert rebuilt["tools"] == TOOLS
        assert rebuilt["rebuilt"] is True
        assert rebuilt["earlier_context_unavailable"] is False


async def test_rebuild_inlines_separate_system_prompt():
    rec = _Recorder()
    sid = rec.call([{"role": "user", "content": "go"}], chain=None, tools=None, system_prompt=SYSTEM)

    rebuilt = await rec.rebuild(sid)
    assert rebuilt["system_prompt"] == SYSTEM


async def test_missing_base_span_is_reported_not_raised():
    rec = _Recorder()
    s1 = rec.call(_msgs("q1"))
    s2 = rec.call(_msgs("q1", "a1", "q2"))
    del rec.spans[s1]

    rebuilt = await rec.rebuild(s2)
    assert rebuilt["earlier_context_unavailable"] is True
    assert [m["content"] for m in rebuilt["messages"]] == ["a1", "q2"]


async def test_missing_registry_entry_is_reported():
    rec = _Recorder()
    sid = rec.call(_msgs("q1"))
    rec.registry.clear()

    rebuilt = await rec.rebuild(sid)
    assert rebuilt["earlier_context_unavailable"] is True


async def test_offloaded_chain_member_is_resolved():
    rec = _Recorder()
    s1 = rec.call(_msgs("q1"))
    s2 = rec.call(_msgs("q1", "a1"))
    real = rec.spans[s1]
    rec.spans[s1] = {"__offloaded__": "k"}

    async def resolve(value):
        return real if value == {"__offloaded__": "k"} else value

    rebuilt = await rec.rebuild(s2, resolve=resolve)
    assert rebuilt["messages"] == _msgs("q1", "a1")


@pytest.mark.parametrize(
    "stored",
    [
        {"messages": [{"role": "user", "content": "old"}], "system_prompt": SYSTEM},
        {"messages": [{"role": "user", "content": "x"}], "prior_message_count": 3},
        "plain text",
        None,
    ],
)
async def test_spans_stored_before_the_change_are_not_rebuilt(stored):
    assert await pc.rebuild_input({}, {"s1": stored}, "s1") is None


def test_is_format2():
    assert pc.is_format2({"format": 2})
    assert not pc.is_format2({"prior_message_count": 2})
    assert not pc.is_format2(None)
