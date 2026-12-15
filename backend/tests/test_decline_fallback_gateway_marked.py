"""A ``cyber`` decline on the AI Gateway tries the models it marks first (#3585).

The static decline fallbacks are other safety-trained models, which can decline
the same request. A gateway policy now ranks its own ``cyber`` decline
fallbacks and marks them on ``/v1/models`` (``"decline_fallback": {"cyber": 1}``,
XTM-One-Platform/ai-gateway#455): they come first, then the static ones, then
the chain. Other categories and outages never reach them.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import httpx
import pytest
from app.llm import router
from app.llm.gateway_provider import (FiligranGatewayProvider, StaticTokenAuth,
                                      _gateway_http_client)
from app.llm.router import FailoverLLMProvider
from tests.test_decline_fallback_models import (_PATHS, _SONNET, _messages,
                                                _Provider, _Session)

_OPUS_4_8 = "claude-opus-4-8"
_SONNET_5 = "claude-sonnet-5"
_FIRST = "open-weights-1"
_SECOND = "open-weights-2"


class _Marking(_Provider):
    """A :class:`_Provider` whose listing marks *marked* per category."""

    def __init__(self, *args, marked: dict[str, tuple[str, ...]], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.marked = marked
        self.waited: list[bool] = []

    async def marked_decline_fallbacks(self, category: str, *, wait: bool = False) -> tuple[str, ...]:
        self.waited.append(wait)
        return self.marked.get(category, ())


def _wrapper(declines: dict[str, str | None], marked: tuple[str, ...] = (_FIRST, _SECOND), **kwargs):
    primary = _Marking(declines=declines, marked={"cyber": marked, "frontier_llm": marked}, **kwargs)
    other = _Provider("openai")
    return FailoverLLMProvider(primary=primary, fallbacks=[other]), primary, other


# ── The order a decline is retried in ──────────────────────────────────────


@pytest.mark.parametrize("call", _PATHS)
async def test_a_cyber_decline_goes_to_the_marked_models_first(call):
    wrapper, primary, other = _wrapper({_SONNET: "cyber"})

    assert await call(wrapper) == f"answered by {_FIRST}"
    assert primary.models_called == [_SONNET, _FIRST]
    assert other.models_called == []
    assert primary.waited == [False]  # the listing in hand answers


@pytest.mark.parametrize("call", _PATHS)
async def test_a_marked_model_that_declines_hands_over_to_the_next(call):
    wrapper, primary, _ = _wrapper({_SONNET: "cyber", _FIRST: "cyber"})

    assert await call(wrapper) == f"answered by {_SECOND}"
    assert primary.models_called == [_SONNET, _FIRST, _SECOND]


async def test_then_the_static_fallbacks_then_the_chain():
    declines = {m: "cyber" for m in (_SONNET, _FIRST, _SECOND, _SONNET_5, _OPUS_4_8)}
    wrapper, primary, other = _wrapper(declines)

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == "answered by None"
    assert primary.models_called == [_SONNET, _FIRST, _SECOND, _SONNET_5, _OPUS_4_8]
    assert other.models_called == [None]


async def test_a_model_with_no_static_fallbacks_gets_the_marked_ones():
    wrapper, _, _ = _wrapper({"claude-sonnet-4-6": "cyber"})

    assert (await wrapper.chat(_messages(), model="claude-sonnet-4-6")).content == f"answered by {_FIRST}"


async def test_a_marked_model_also_static_or_requested_is_asked_once():
    declines = {m: "cyber" for m in (_SONNET, _OPUS_4_8, _SONNET_5)}
    wrapper, primary, _ = _wrapper(declines, marked=(_SONNET, _OPUS_4_8, _FIRST))

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == f"answered by {_FIRST}"
    assert primary.models_called == [_SONNET, _OPUS_4_8, _FIRST]


async def test_a_frontier_llm_decline_never_reaches_them():
    wrapper, primary, _ = _wrapper({_SONNET: "frontier_llm"})

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == f"answered by {_SONNET_5}"
    assert primary.models_called == [_SONNET, _SONNET_5]
    assert primary.waited == []


async def test_a_category_that_never_fails_over_never_reaches_them():
    wrapper, primary, _ = _wrapper({_SONNET: "bio"})

    with pytest.raises(Exception):  # noqa: B017 - the decline itself, or the chain's error
        await wrapper.chat(_messages(), model=_SONNET)
    assert _FIRST not in primary.models_called
    assert primary.waited == []


async def test_an_outage_never_reaches_them():
    wrapper, primary, other = _wrapper({}, errors={_SONNET: RuntimeError("upstream down")})

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == "answered by None"
    assert primary.models_called == [_SONNET]
    assert other.models_called == [None]
    assert primary.waited == []


async def test_a_direct_provider_behaves_as_before():
    primary = _Provider(declines={_SONNET: "cyber"})
    wrapper = FailoverLLMProvider(primary=primary, fallbacks=[])

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == f"answered by {_SONNET_5}"


async def test_the_run_stays_on_the_marked_model_that_answered():
    wrapper, primary, _ = _wrapper({_SONNET: "cyber"})

    await wrapper.chat(_messages(), model=_SONNET)
    await wrapper.chat(_messages(), model=_SONNET)

    assert primary.models_called == [_SONNET, _FIRST, _FIRST]


async def test_a_routed_marked_model_that_declines_moves_on_to_the_next():
    wrapper, primary, _ = _wrapper({_SONNET: "cyber"})
    await wrapper.chat(_messages(), model=_SONNET)
    primary.declines[_FIRST] = "cyber"

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == f"answered by {_SECOND}"
    assert primary.models_called == [_SONNET, _FIRST, _FIRST, _SECOND]


async def test_structured_output_and_reasoning_effort_are_kept():
    wrapper, primary, _ = _wrapper({_SONNET: "cyber"})

    await wrapper.chat(_messages(), model=_SONNET, reasoning_effort="high", structured_output={"type": "object"})

    _, kwargs = primary.calls[-1]
    assert kwargs.get("reasoning_effort") == "high"
    assert kwargs.get("structured_output") == {"type": "object"}


async def test_the_answer_names_the_marked_model():
    wrapper, _, _ = _wrapper({_SONNET: "cyber"})

    await wrapper.chat(_messages(), model=_SONNET)

    assert wrapper.last_model == _FIRST


async def test_every_marked_and_static_model_declining_exhausts_the_chain():
    declines = {m: "cyber" for m in (_SONNET, _FIRST, _SECOND, _SONNET_5, _OPUS_4_8)}
    primary = _Marking(declines=declines, marked={"cyber": (_FIRST, _SECOND)})
    wrapper = FailoverLLMProvider(primary=primary, fallbacks=[])

    with pytest.raises(Exception):  # noqa: B017 - how an exhausted chain surfaces is not this test's
        await wrapper.chat(_messages(), model=_SONNET)
    assert primary.models_called == [_SONNET, _FIRST, _SECOND, _SONNET_5, _OPUS_4_8]


# ── What the gateway marks ─────────────────────────────────────────────────


def _entry(model: str, types: list[str] | None = None, **extra) -> dict:
    return {"id": model, "object": "model", "created": 1, "owned_by": "x", "types": types or ["chat"], **extra}


def _gateway(entries: list[dict] | None, *, hang: asyncio.Event | None = None) -> FiligranGatewayProvider:
    async def handler(request: httpx.Request) -> httpx.Response:
        if hang is not None:
            await hang.wait()
        if entries is None:
            return httpx.Response(500, json={"error": {"message": "down"}})
        return httpx.Response(200, json={"object": "list", "data": entries})

    client = _gateway_http_client(StaticTokenAuth("tok"), "tok", transport=httpx.MockTransport(handler))
    return FiligranGatewayProvider(api_key="http://gateway.local||||tok", http_client=client)


async def test_the_gateway_lists_its_marked_models_by_rank():
    provider = _gateway(
        [
            _entry(_SONNET),
            _entry(_SECOND, decline_fallback={"cyber": 2}),
            _entry(_FIRST, decline_fallback={"cyber": 1, "bio": 1}),
            _entry("open-weights-3", decline_fallback={"cyber": 2}),
        ]
    )

    assert await provider.marked_decline_fallbacks("cyber", wait=True) == (_FIRST, _SECOND, "open-weights-3")
    assert await provider.marked_decline_fallbacks("bio", wait=True) == (_FIRST,)
    assert await provider.marked_decline_fallbacks("frontier_llm", wait=True) == ()


@pytest.mark.parametrize(
    "entry",
    [
        _entry(_FIRST, types=["image"], decline_fallback={"cyber": 1}),  # not chat
        _entry(_FIRST, decline_fallback={"cyber": True}),
        _entry(_FIRST, decline_fallback={"cyber": "1"}),
        _entry(_FIRST, decline_fallback={"cyber": 0}),
        _entry(_FIRST, decline_fallback=["cyber"]),
        _entry(_FIRST, decline_fallback=None),
        _entry(_FIRST),  # an older gateway
    ],
)
async def test_a_mark_of_the_wrong_shape_or_on_a_non_chat_model_is_ignored(entry):
    provider = _gateway([entry])

    assert await provider.marked_decline_fallbacks("cyber", wait=True) == ()


async def test_a_failed_listing_marks_none():
    assert await _gateway(None).marked_decline_fallbacks("cyber", wait=True) == ()


async def test_a_hanging_listing_never_holds_a_decline():
    hang = asyncio.Event()
    provider = _gateway([_entry(_FIRST, decline_fallback={"cyber": 1})], hang=hang)

    assert await asyncio.wait_for(provider.marked_decline_fallbacks("cyber"), 1) == ()
    hang.set()
    await provider._listing_refresh
    assert await provider.marked_decline_fallbacks("cyber") == (_FIRST,)


async def test_a_provider_marks_none_by_default():
    assert await _Provider().marked_decline_fallbacks("cyber") == ()


# ── A gateway that marks one gets the wrapper ──────────────────────────────


@pytest.mark.parametrize(("marked", "wrapped"), [((_FIRST,), True), ((), False)])
def test_a_single_gateway_is_wrapped_when_it_marks_a_cyber_fallback(monkeypatch, marked, wrapped):
    model = "claude-sonnet-4-6"  # no static decline fallbacks
    configs = [SimpleNamespace(id=uuid.uuid4(), provider="anthropic", available_models=[model], default_model=None)]
    primary = _Marking("anthropic", marked={"cyber": marked})

    async def _platform_settings(_db):
        return SimpleNamespace(agent_default_model=None, agent_default_provider_id=None, fallback_model=None)

    monkeypatch.setattr("app.api.v1.platform_settings_helpers.get_platform_settings", _platform_settings)
    monkeypatch.setattr(router, "_get_cached_provider", lambda cfg: primary)

    provider, _ = asyncio.run(router.get_llm_for_user(_Session(configs), user_id=None, model_override=model))

    assert isinstance(provider, FailoverLLMProvider) is wrapped
    assert primary.waited == [True]
    if wrapped:
        assert not provider.has_configured_fallbacks  # the LLM proxy still unwraps it


def test_the_first_listing_is_read_even_when_another_fallback_wraps(monkeypatch):
    """Aikido on #3587: a static fallback short-circuited the read, so the first decline saw no marks."""
    configs = [SimpleNamespace(id=uuid.uuid4(), provider="anthropic", available_models=[_SONNET], default_model=None)]
    primary = _Marking("anthropic", marked={"cyber": (_FIRST,)})

    async def _platform_settings(_db):
        return SimpleNamespace(agent_default_model=None, agent_default_provider_id=None, fallback_model=None)

    monkeypatch.setattr("app.api.v1.platform_settings_helpers.get_platform_settings", _platform_settings)
    monkeypatch.setattr(router, "_get_cached_provider", lambda cfg: primary)

    provider, _ = asyncio.run(router.get_llm_for_user(_Session(configs), user_id=None, model_override=_SONNET))

    assert isinstance(provider, FailoverLLMProvider)
    assert primary.waited == [True]


async def test_a_stale_listing_never_holds_a_run_start():
    hang = asyncio.Event()
    hang.set()
    provider = _gateway([_entry(_FIRST, decline_fallback={"cyber": 1})], hang=hang)
    assert await provider.marked_decline_fallbacks("cyber", wait=True) == (_FIRST,)

    hang.clear()
    provider._listed_defaults_until = 0.0  # the listing went stale and the gateway now hangs
    assert await asyncio.wait_for(provider.marked_decline_fallbacks("cyber", wait=True), 1) == (_FIRST,)
    hang.set()
    await provider._listing_refresh


async def test_a_run_routed_to_a_static_fallback_still_tries_the_marked_models_on_a_cyber_decline():
    """Review on #3587: the route was chosen from the static list, so slicing the merged one skipped the marks."""
    wrapper, primary, _ = _wrapper({_SONNET: "frontier_llm"})
    await wrapper.chat(_messages(), model=_SONNET)  # routed to Sonnet 5
    primary.declines[_SONNET_5] = "cyber"

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == f"answered by {_FIRST}"
    assert primary.models_called == [_SONNET, _SONNET_5, _SONNET_5, _FIRST]


async def test_a_run_routed_to_a_marked_model_still_tries_every_static_fallback():
    wrapper, primary, _ = _wrapper({_SONNET: "cyber", _SONNET_5: "cyber"})
    await wrapper.chat(_messages(), model=_SONNET)  # routed to open-weights-1
    primary.declines.update({_FIRST: "cyber", _SECOND: "cyber"})

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == f"answered by {_OPUS_4_8}"
    assert primary.models_called == [_SONNET, _FIRST, _FIRST, _SECOND, _SONNET_5, _OPUS_4_8]


async def test_a_route_to_a_model_both_marked_and_static_keeps_the_higher_ranked_marks():
    """Aikido on #3587: the route came from the static list, so slicing the marked one skipped _FIRST."""
    wrapper, primary, _ = _wrapper({_SONNET: "frontier_llm", _SONNET_5: "frontier_llm"}, marked=(_FIRST, _OPUS_4_8))
    await wrapper.chat(_messages(), model=_SONNET)  # routed to Opus 4.8, a static fallback
    primary.declines[_OPUS_4_8] = "cyber"

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == f"answered by {_FIRST}"


async def test_marked_models_that_declined_in_this_run_are_not_asked_again():
    """Aikido on #3587: a decline is billed, so a model that declined in this run is not re-asked."""
    declines = {m: "cyber" for m in (_SONNET, _FIRST, _SECOND)}
    wrapper, primary, _ = _wrapper(declines)
    await wrapper.chat(_messages(), model=_SONNET)  # marks decline, Sonnet 5 answers and is routed
    primary.declines[_SONNET_5] = "cyber"

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == f"answered by {_OPUS_4_8}"
    assert primary.models_called == [_SONNET, _FIRST, _SECOND, _SONNET_5, _SONNET_5, _OPUS_4_8]


async def test_a_marked_model_that_only_failed_transiently_is_asked_again():
    wrapper, primary, _ = _wrapper({_SONNET: "cyber"}, errors={_FIRST: RuntimeError("429")})
    await wrapper.chat(_messages(), model=_SONNET)  # _FIRST fails, _SECOND answers and is routed
    primary.declines[_SECOND] = "cyber"
    primary.errors.clear()

    assert (await wrapper.chat(_messages(), model=_SONNET)).content == f"answered by {_FIRST}"
