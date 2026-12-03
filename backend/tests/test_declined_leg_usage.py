"""A failover leg the model declined is billed: its usage is charged to the call.

A decline hands the request to the next target, and the declined leg's usage
used to go with the error the chain swallowed: a failover that ended on an
answer reported that answer's usage only, and an exhausted chain none at all
outside the last leg. Traces, run budgets and cost accounting undercounted it.
"""

from __future__ import annotations

import pytest

from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse, ModelDeclinedError, StreamUsageSink
from app.llm.router import AllProvidersFailedError, FailoverLLMProvider
from app.tools import agent_loop as al

_SONNET = "claude-sonnet-5-5"
_PRIMARY_USAGE = {"input_tokens": 1_000, "output_tokens": 3, "cache_read_input_tokens": 400}
_SECOND_USAGE = {"input_tokens": 900, "output_tokens": 5}
_ANSWER_USAGE = {"input_tokens": 800, "output_tokens": 50, "cache_read_input_tokens": 100}


def _messages() -> list[ChatMessage]:
    return [ChatMessage(role="user", content="Chain the next attack step.")]


class _Provider(BaseLLMProvider):
    """Declines with *usage* on the models in *declines*, answers on any other."""

    default_model = _SONNET
    context_window = 100_000

    def __init__(
        self,
        name: str = "anthropic",
        *,
        declines: dict[str, dict] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.provider_name = name
        self.provider_config_id = None
        self.declines = declines or {}
        self.error = error

    def _answer(self, model: str | None) -> ChatResponse:
        if self.error is not None:
            raise self.error
        requested = model or self.default_model
        if requested in self.declines:
            raise ModelDeclinedError(model=requested, category="cyber", usage=dict(self.declines[requested]))
        self.last_usage = dict(_ANSWER_USAGE)
        return ChatResponse(content=f"answered by {requested}", model=requested, usage=dict(_ANSWER_USAGE))

    async def chat(self, messages, model=None, **kwargs):
        return self._answer(model)

    def _streamed(self, model: str | None, kwargs: dict) -> ChatResponse:
        """A streaming attempt: it restarts the sink and reports its usage, a decline's too."""
        sink = kwargs.get("usage_sink")
        if sink is not None:
            sink.restart()
        try:
            answer = self._answer(model)
        except ModelDeclinedError as exc:
            if sink is not None:
                sink.report(exc.usage)
            raise
        if sink is not None:
            sink.report(answer.usage)
        return answer

    async def chat_stream(self, messages, model=None, **kwargs):
        yield self._streamed(model, kwargs).content

    async def chat_stream_with_tools(self, messages, tools=None, *, on_token=None, model=None, **kwargs):
        return self._streamed(model, kwargs)

    async def embed(self, text, model=None):
        return [0.0]

    async def list_models(self):
        return []


def _sum(*usages: dict) -> dict:
    total: dict = {}
    for usage in usages:
        for key, value in usage.items():
            total[key] = total.get(key, 0) + value
    return total


async def _chat(wrapper: FailoverLLMProvider) -> dict:
    return (await wrapper.chat(_messages(), model=_SONNET)).usage


async def _chat_with_tools(wrapper: FailoverLLMProvider) -> dict:
    return (await wrapper.chat_stream_with_tools(_messages(), model=_SONNET)).usage


async def _stream(wrapper: FailoverLLMProvider) -> dict:
    async for _ in wrapper.chat_stream(_messages(), model=_SONNET):
        pass
    return wrapper.last_usage


_PATHS = [
    pytest.param(_chat, id="chat"),
    pytest.param(_chat_with_tools, id="chat_stream_with_tools"),
    pytest.param(_stream, id="chat_stream"),
]


@pytest.mark.parametrize("call", _PATHS)
async def test_an_answer_after_declines_carries_their_usage(call):
    declines = {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE}
    wrapper = FailoverLLMProvider(primary=_Provider(declines=declines), fallbacks=[])

    assert await call(wrapper) == _sum(_PRIMARY_USAGE, _SECOND_USAGE, _ANSWER_USAGE)


@pytest.mark.parametrize("call", _PATHS)
async def test_an_answer_without_a_decline_keeps_its_own_usage(call):
    wrapper = FailoverLLMProvider(
        primary=_Provider(error=RuntimeError("503")),
        fallbacks=[_Provider("openai")],
    )

    assert await call(wrapper) == _ANSWER_USAGE


@pytest.mark.parametrize("call", _PATHS)
async def test_an_exhausted_chain_carries_every_declined_legs_usage(call):
    declines = {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE, "claude-opus-4-8": _SECOND_USAGE}
    wrapper = FailoverLLMProvider(
        primary=_Provider(declines=declines),
        fallbacks=[_Provider("openai", error=RuntimeError("503"))],
    )

    with pytest.raises(AllProvidersFailedError) as caught:
        await call(wrapper)

    assert caught.value.declined_usage == _sum(_PRIMARY_USAGE, _SECOND_USAGE, _SECOND_USAGE)


def test_a_chain_without_a_decline_carries_no_usage():
    error = AllProvidersFailedError([("anthropic", RuntimeError("503"))])

    assert error.declined_usage == {}


def _abort(error: BaseException, sink: StreamUsageSink | None) -> list[dict]:
    merged: list[dict] = []
    al._end_aborted_generation(None, error, sink, lambda usage, served_model=None: merged.append(usage))
    return merged


def _exhausted(*legs: Exception) -> AllProvidersFailedError:
    return AllProvidersFailedError([("anthropic", leg) for leg in legs])


def test_the_loop_charges_an_exhausted_chains_declined_legs():
    error = _exhausted(
        ModelDeclinedError(model=_SONNET, category="cyber", usage=dict(_PRIMARY_USAGE)),
        ModelDeclinedError(model="claude-sonnet-5", category="cyber", usage=dict(_SECOND_USAGE)),
    )

    assert _abort(error, None) == [_sum(_PRIMARY_USAGE, _SECOND_USAGE)]


async def test_the_loop_charges_a_streamed_exhausted_chain_once():
    """Each streamed decline reported its usage to the sink and the wrapper
    kept it there: the sink holds every leg, the error's copy is not added."""
    sink = StreamUsageSink()
    declines = {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE, "claude-opus-4-8": _SECOND_USAGE}
    wrapper = FailoverLLMProvider(primary=_Provider(declines=declines), fallbacks=[])

    with pytest.raises(AllProvidersFailedError) as caught:
        await wrapper.chat_stream_with_tools(_messages(), model=_SONNET, usage_sink=sink)

    assert _abort(caught.value, sink) == [_sum(_PRIMARY_USAGE, _SECOND_USAGE, _SECOND_USAGE)]


async def test_a_streamed_answer_after_declines_is_charged_once_from_its_response():
    """The response carries the declined legs; the caller settles the sink."""
    sink = StreamUsageSink()
    wrapper = FailoverLLMProvider(primary=_Provider(declines={_SONNET: _PRIMARY_USAGE}), fallbacks=[])

    response = await wrapper.chat_stream_with_tools(_messages(), model=_SONNET, usage_sink=sink)
    sink.settle()

    assert response.usage == _sum(_PRIMARY_USAGE, _ANSWER_USAGE)
    assert _abort(RuntimeError("late"), sink) == []


def test_a_kept_attempt_survives_the_next_restart():
    sink = StreamUsageSink()
    sink.report(dict(_PRIMARY_USAGE))
    sink.keep(dict(_PRIMARY_USAGE))
    sink.restart()
    sink.report(dict(_ANSWER_USAGE))

    assert sink.reported_usage == _ANSWER_USAGE  # the attempt in flight only
    assert sink.take() == _sum(_PRIMARY_USAGE, _ANSWER_USAGE)
    assert sink.take() == {}


def test_a_kept_attempt_whose_error_carries_no_usage_keeps_what_it_reported():
    sink = StreamUsageSink()
    sink.report(dict(_PRIMARY_USAGE))
    sink.keep({})
    sink.restart()

    assert sink.take() == _PRIMARY_USAGE


def test_a_settled_sink_drops_its_kept_attempts():
    sink = StreamUsageSink()
    sink.keep(dict(_PRIMARY_USAGE))
    sink.settle()

    assert sink.take() == {}


async def test_the_proxy_reports_an_exhausted_chains_declined_usage(monkeypatch):
    from types import SimpleNamespace

    from app.api.v1 import llm_proxy

    async def _track(*_args, **_kwargs):
        return None

    monkeypatch.setattr(llm_proxy, "_end_langfuse_trace", lambda *_a, **_k: None)
    monkeypatch.setattr(llm_proxy, "_track_model_usage", _track)
    declines = {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE, "claude-opus-4-8": _SECOND_USAGE}
    wrapper = FailoverLLMProvider(primary=_Provider(declines=declines), fallbacks=[])
    body = SimpleNamespace(
        stream=False,
        temperature=None,
        reasoning_effort=None,
        top_p=None,
        stop=None,
        tools=None,
        tool_choice=None,
        model_extra=None,
    )

    response = await llm_proxy._proxy_via_provider_chat(
        wrapper,
        body,
        [{"role": "user", "content": "hi"}],
        _SONNET,
        100,
        None,
        user_id="u1",
    )

    assert response["choices"][0]["finish_reason"] == "content_filter"
    assert response["usage"] == _sum(_PRIMARY_USAGE, _SECOND_USAGE, _SECOND_USAGE)


def test_a_nested_chains_declined_usage_is_counted():
    inner = _exhausted(ModelDeclinedError(model=_SONNET, category="cyber", usage=dict(_PRIMARY_USAGE)))
    outer = AllProvidersFailedError(
        [
            ("anthropic", ModelDeclinedError(model=_SONNET, category="cyber", usage=dict(_SECOND_USAGE))),
            ("anthropic", inner),
        ]
    )

    assert outer.declined_usage == _sum(_SECOND_USAGE, _PRIMARY_USAGE)


@pytest.mark.parametrize(
    ("declines", "expected"),
    [
        pytest.param(
            {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE, "claude-opus-4-8": _SECOND_USAGE},
            _sum(_PRIMARY_USAGE, _SECOND_USAGE, _SECOND_USAGE),
            id="exhausted",
        ),
        pytest.param(
            {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE},
            _sum(_PRIMARY_USAGE, _SECOND_USAGE, _ANSWER_USAGE),
            id="answered",
        ),
    ],
)
async def test_the_proxy_stream_traces_every_declined_leg_once(monkeypatch, declines, expected):
    from types import SimpleNamespace

    from app.api.v1 import llm_proxy

    traced: list[dict] = []

    async def _noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(llm_proxy, "_end_langfuse_trace", lambda *_a, **kw: traced.append(kw))
    monkeypatch.setattr(llm_proxy, "_track_model_usage", _noop)
    monkeypatch.setattr(llm_proxy, "_meter_finished_stream", _noop)
    wrapper = FailoverLLMProvider(primary=_Provider(declines=declines), fallbacks=[])
    body = SimpleNamespace(
        stream=True,
        temperature=None,
        reasoning_effort=None,
        top_p=None,
        stop=None,
        tools=None,
        tool_choice=None,
        model_extra=None,
    )

    response = await llm_proxy._proxy_via_provider_chat(
        wrapper, body, [{"role": "user", "content": "hi"}], _SONNET, 100, None, user_id="u1"
    )
    _ = [frame async for frame in response.body_iterator]

    assert [kw.get("usage") for kw in traced] == [expected]
