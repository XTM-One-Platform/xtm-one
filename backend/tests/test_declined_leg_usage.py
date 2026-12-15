"""A failover leg the model declined is billed: its usage is charged to the call.

A decline hands the request to the next target, and the declined leg's usage
used to go with the error the chain swallowed: a failover that ended on an
answer reported that answer's usage only, and an exhausted chain none at all
outside the last leg. Traces, run budgets and cost accounting undercounted it.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from app.llm.base import (USAGE_PARTS_KEY, BaseLLMProvider, ChatMessage,
                          ChatResponse, ModelDeclinedError, StreamUsageSink,
                          usage_of_legs)
from app.llm.router import AllProvidersFailedError, FailoverLLMProvider
from app.services.langfuse_tracing import usage_token_totals
from app.services.tracing.cost_calculator import ModelPrice, price_usage
from app.tools import agent_loop as al
from app.tools.run_budget import RunBudget, count_usage_tokens

_SONNET = "claude-sonnet-5-5"
_PRIMARY_USAGE = {"input_tokens": 1_000, "output_tokens": 3, "cache_read_input_tokens": 400}
_SECOND_USAGE = {"input_tokens": 900, "output_tokens": 5}
_ANSWER_USAGE = {"input_tokens": 800, "output_tokens": 50, "cache_read_input_tokens": 100}
_OPENAI_USAGE = {"prompt_tokens": 800, "completion_tokens": 50, "total_tokens": 850}
_OPUS = "claude-opus-4-8"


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
        answer_usage: dict | None = None,
        default_model: str = _SONNET,
    ) -> None:
        self.default_model = default_model
        self.provider_name = name
        self.provider_config_id = None
        self.declines = declines or {}
        self.error = error
        self.answer_usage = answer_usage or _ANSWER_USAGE

    def _answer(self, model: str | None) -> ChatResponse:
        if self.error is not None:
            raise self.error
        requested = model or self.default_model
        if requested in self.declines:
            raise ModelDeclinedError(model=requested, category="cyber", usage=dict(self.declines[requested]))
        self.last_usage = dict(self.answer_usage)
        return ChatResponse(content=f"answered by {requested}", model=requested, usage=dict(self.answer_usage))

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


def _legs(*legs: tuple[str | None, dict]) -> dict:
    """The flat sum with each leg kept apart, as the wrapper reports it."""
    return usage_of_legs(list(legs))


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

    usage = await call(wrapper)

    assert usage == _legs((_SONNET, _PRIMARY_USAGE), ("claude-sonnet-5", _SECOND_USAGE), (_OPUS, _ANSWER_USAGE))
    assert {k: v for k, v in usage.items() if k != USAGE_PARTS_KEY} == _sum(
        _PRIMARY_USAGE, _SECOND_USAGE, _ANSWER_USAGE
    )


@pytest.mark.parametrize("call", _PATHS)
async def test_an_answer_without_a_decline_keeps_its_own_usage(call):
    wrapper = FailoverLLMProvider(
        primary=_Provider(error=RuntimeError("503")),
        fallbacks=[_Provider("openai")],
    )

    assert await call(wrapper) == _ANSWER_USAGE


@pytest.mark.parametrize("call", _PATHS)
async def test_an_exhausted_chain_carries_every_declined_legs_usage(call):
    declines = {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE, _OPUS: _SECOND_USAGE}
    wrapper = FailoverLLMProvider(
        primary=_Provider(declines=declines),
        fallbacks=[_Provider("openai", error=RuntimeError("503"))],
    )

    with pytest.raises(AllProvidersFailedError) as caught:
        await call(wrapper)

    assert caught.value.declined_usage == _legs(
        (_SONNET, _PRIMARY_USAGE), ("claude-sonnet-5", _SECOND_USAGE), (_OPUS, _SECOND_USAGE)
    )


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

    assert _abort(error, None) == [_legs((_SONNET, _PRIMARY_USAGE), ("claude-sonnet-5", _SECOND_USAGE))]


async def test_the_loop_charges_a_streamed_exhausted_chain_once():
    """Each streamed decline reported its usage to the sink and the wrapper
    kept it there: the sink holds every leg, the error's copy is not added."""
    sink = StreamUsageSink()
    declines = {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE, _OPUS: _SECOND_USAGE}
    wrapper = FailoverLLMProvider(primary=_Provider(declines=declines), fallbacks=[])

    with pytest.raises(AllProvidersFailedError) as caught:
        await wrapper.chat_stream_with_tools(_messages(), model=_SONNET, usage_sink=sink)

    assert _abort(caught.value, sink) == [
        _legs((_SONNET, _PRIMARY_USAGE), ("claude-sonnet-5", _SECOND_USAGE), (_OPUS, _SECOND_USAGE))
    ]


async def test_a_streamed_answer_after_declines_is_charged_once_from_its_response():
    """The response carries the declined legs; the caller settles the sink."""
    sink = StreamUsageSink()
    wrapper = FailoverLLMProvider(primary=_Provider(declines={_SONNET: _PRIMARY_USAGE}), fallbacks=[])

    response = await wrapper.chat_stream_with_tools(_messages(), model=_SONNET, usage_sink=sink)
    sink.settle()

    assert response.usage == _legs((_SONNET, _PRIMARY_USAGE), ("claude-sonnet-5", _ANSWER_USAGE))
    assert _abort(RuntimeError("late"), sink) == []


def test_a_kept_attempt_survives_the_next_restart():
    sink = StreamUsageSink()
    sink.report(dict(_PRIMARY_USAGE))
    sink.keep(dict(_PRIMARY_USAGE))
    sink.restart()
    sink.report(dict(_ANSWER_USAGE))

    assert sink.reported_usage == _ANSWER_USAGE  # the attempt in flight only
    assert sink.take() == _legs((None, _PRIMARY_USAGE), (None, _ANSWER_USAGE))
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
    declines = {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE, _OPUS: _SECOND_USAGE}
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
    # The client reads the legs' normalised totals: cached input counts as prompt.
    assert response["usage"] == {"prompt_tokens": 3_200, "completion_tokens": 13, "total_tokens": 3_213}


def test_a_nested_chains_declined_usage_is_counted():
    inner = _exhausted(ModelDeclinedError(model=_SONNET, category="cyber", usage=dict(_PRIMARY_USAGE)))
    outer = AllProvidersFailedError(
        [
            ("anthropic", ModelDeclinedError(model=_SONNET, category="cyber", usage=dict(_SECOND_USAGE))),
            ("anthropic", inner),
        ]
    )

    assert outer.declined_usage == _legs((_SONNET, _SECOND_USAGE), (_SONNET, _PRIMARY_USAGE))


@pytest.mark.parametrize(
    ("declines", "expected"),
    [
        pytest.param(
            {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE, _OPUS: _SECOND_USAGE},
            _legs((_SONNET, _PRIMARY_USAGE), ("claude-sonnet-5", _SECOND_USAGE), (_OPUS, _SECOND_USAGE)),
            id="exhausted",
        ),
        pytest.param(
            {_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _SECOND_USAGE},
            _legs((_SONNET, _PRIMARY_USAGE), ("claude-sonnet-5", _SECOND_USAGE), (_OPUS, _ANSWER_USAGE)),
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


# ── Legs reporting in different conventions ────────────────────────────────

_PRICE = ModelPrice(
    provider="anthropic",
    model_id=_SONNET,
    model_pattern=None,
    input_price_per_1m=Decimal("3"),
    output_price_per_1m=Decimal("15"),
    cache_read_price_per_1m=Decimal("0.30"),
    cache_write_price_per_1m=Decimal("3.75"),
    effective_from=date(2026, 1, 1),
    is_custom=False,
)


def _cross_vendor_wrapper() -> FailoverLLMProvider:
    """An Anthropic decline answered by an OpenAI-format fallback: ``input_tokens`` then ``prompt_tokens``."""
    return FailoverLLMProvider(
        primary=_Provider(declines={_SONNET: _PRIMARY_USAGE, "claude-sonnet-5": _PRIMARY_USAGE, _OPUS: _PRIMARY_USAGE}),
        fallbacks=[_Provider("openai", answer_usage=_OPENAI_USAGE)],
    )


@pytest.mark.parametrize("call", _PATHS)
async def test_a_cross_vendor_failover_counts_every_leg_in_its_own_convention(call):
    usage = await call(_cross_vendor_wrapper())

    legs = [part["usage"] for part in usage[USAGE_PARTS_KEY]]
    assert legs == [_PRIMARY_USAGE] * 3 + [_OPENAI_USAGE]
    assert count_usage_tokens(usage) == 3 * count_usage_tokens(_PRIMARY_USAGE) + count_usage_tokens(_OPENAI_USAGE)


async def test_the_budget_prices_each_leg_of_a_cross_vendor_failover():
    usage = await _chat(_cross_vendor_wrapper())
    budget = RunBudget(max_total_tokens=1_000_000, price=_PRICE)

    budget.record_llm_usage(usage)

    expected = 3 * price_usage(_PRIMARY_USAGE, _PRICE).total_cost + price_usage(_OPENAI_USAGE, _PRICE).total_cost
    assert budget.spent_cost_usd == expected > 0
    assert budget.spent_tokens == count_usage_tokens(usage)


def _abort_models(error: BaseException, sink: StreamUsageSink | None) -> list[str | None]:
    models: list[str | None] = []
    al._end_aborted_generation(None, error, sink, lambda usage, served_model=None: models.append(served_model))
    return models


_GPT = "gpt-test"
_GPT_DECLINE = {"prompt_tokens": 900, "completion_tokens": 0, "total_tokens": 900}


def _lone_decline_wrapper() -> FailoverLLMProvider:
    """The primary fails with a 503, the OpenAI fallback declines: one declined leg, not the run's model."""
    return FailoverLLMProvider(
        primary=_Provider(error=RuntimeError("503")),
        fallbacks=[_Provider("openai", declines={_GPT: _GPT_DECLINE}, default_model=_GPT)],
    )


async def test_a_lone_declined_leg_keeps_its_model():
    with pytest.raises(AllProvidersFailedError) as caught:
        await _chat(_lone_decline_wrapper())

    assert caught.value.declined_usage[USAGE_PARTS_KEY] == [{"model": _GPT, "usage": _GPT_DECLINE}]
    assert _abort_models(caught.value, None) == [_GPT]


async def test_a_lone_streamed_declined_leg_keeps_its_model():
    sink = StreamUsageSink()

    with pytest.raises(AllProvidersFailedError) as caught:
        await _lone_decline_wrapper().chat_stream_with_tools(_messages(), model=_SONNET, usage_sink=sink)

    assert _abort_models(caught.value, sink) == [_GPT]


async def test_the_proxy_client_reads_every_leg_of_a_cross_vendor_failover(monkeypatch):
    from types import SimpleNamespace

    from app.api.v1 import llm_proxy

    async def _track(*_args, **_kwargs):
        return None

    monkeypatch.setattr(llm_proxy, "_end_langfuse_trace", lambda *_a, **_k: None)
    monkeypatch.setattr(llm_proxy, "_track_model_usage", _track)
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
        _cross_vendor_wrapper(), body, [{"role": "user", "content": "hi"}], _SONNET, 100, None, user_id="u1"
    )

    legs = [_PRIMARY_USAGE] * 3 + [_OPENAI_USAGE]
    prompt = sum(usage_token_totals(leg)[0] for leg in legs)
    completion = sum(usage_token_totals(leg)[1] for leg in legs)
    assert response["usage"] == {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
