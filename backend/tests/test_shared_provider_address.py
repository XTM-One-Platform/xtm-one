"""The shared provider address serves GitHub and LinkedIn while they have an OAuth default, 404 otherwise.

``/api/hooks/providers/{provider}`` belongs to an app an administrator sets up once
for all users. A provider declares it (``WebhookAdapter.shared_address``); a new
integration does not get it by omission.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.v1 import webhooks
from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.api.v1.webhooks import _AssignmentMatcher, _ProviderRouting
from app.integrations.webhook_adapter import webhook_adapter, webhook_adapters
from app.services.ctem.signals import signal_sources as ctem_signal_sources

#: The whole list. Adding a provider is a decision: its real events must arrive on this address.
SERVED = {"github", "linkedin"}
NOT_SERVED = [
    "microsoft",
    "slack",
    "jira",
    "google",
    "notion",
    "opencrq",
    "hubspot",
    "not-a-provider",
    "GitHub",
    "__init__",
]
NOT_FOUND = (404, {"detail": "Not Found"})


def _matching(provider: str, *, default: bool = False) -> _ProviderRouting:
    """A snapshot in which an active assignment takes every event of *provider*."""
    return _ProviderRouting(
        oauth_default_exists=default,
        extra_config_enc=None,
        client_secret_enc=None,
        has_agents=True,
        matchers=(
            _AssignmentMatcher(
                agent_id="a",
                assignment_id="w",
                trigger_type="webhook",
                provider=None,
                event="",
                path=provider,
                events_filter=(),
                integrations=(),
            ),
        ),
    )


@pytest.fixture
def route(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """The webhook router over HTTP; a database session is an error, a started assignment is recorded."""

    def _no_session() -> None:
        raise AssertionError("a database session was opened")

    trigger = AsyncMock()
    monkeypatch.setattr(webhooks, "async_session", _no_session)
    monkeypatch.setattr(webhooks, "trigger_assignment", trigger)
    monkeypatch.setattr(webhooks, "oauth_default_mark", AsyncMock(return_value=None))
    webhooks._invalidate_provider_routing_cache()
    app = FastAPI()
    app.include_router(webhooks.router, prefix="/api/hooks")
    yield SimpleNamespace(client=TestClient(app), trigger=trigger)
    webhooks._invalidate_provider_routing_cache()


def test_the_served_providers_are_an_explicit_list() -> None:
    assert {provider for provider, adapter in webhook_adapters() if adapter.shared_address} == SERVED
    assert {provider for provider in PROVIDER_CATALOG if webhook_adapter(provider).shared_address} == SERVED


@pytest.mark.parametrize("provider", NOT_SERVED)
def test_any_other_name_is_a_404_and_starts_nothing(route: SimpleNamespace, provider: str) -> None:
    webhooks._provider_routing_cache[provider] = (time.monotonic(), _matching(provider))
    assert webhooks._match_provider_assignments(_matching(provider), provider, "new_email")
    url = f"/api/hooks/providers/{provider}"
    for body in ({"type": "new_email"}, {"type": "url_verification", "challenge": "c"}, {}):
        posted = route.client.post(url, json=body)
        assert (posted.status_code, posted.json()) == NOT_FOUND
    for params in ({}, {"challengeCode": "890e4665-4dfe-4ab1-b689-ed553bceeed0"}):
        read = route.client.get(url, params=params)
        assert (read.status_code, read.json()) == NOT_FOUND
    route.trigger.assert_not_awaited()


@pytest.mark.parametrize("provider", sorted(SERVED))
def test_a_served_provider_without_an_oauth_default_is_the_same_404(
    route: SimpleNamespace, provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim = AsyncMock()
    monkeypatch.setattr(webhooks, "_claim_webhook_dedup_slot", claim)
    # Inside the retry age whatever the load of the worker: the cached absence answers.
    monkeypatch.setattr(webhooks, "_PROVIDER_ROUTING_SIG_RETRY_MIN_AGE_SECONDS", float("inf"))
    monkeypatch.setattr(webhooks, "_PROVIDER_ROUTING_TTL_SECONDS", float("inf"))
    webhooks._provider_routing_cache[provider] = (time.monotonic(), _matching(provider))
    url = f"/api/hooks/providers/{provider}"
    for headers in ({}, {"X-Hub-Signature-256": "sha256=00", "X-LI-Signature": "00"}):
        posted = route.client.post(url, json={"action": "opened"}, headers=headers)
        assert (posted.status_code, posted.json()) == NOT_FOUND
    for params in ({}, {"challengeCode": "890e4665-4dfe-4ab1-b689-ed553bceeed0"}):
        read = route.client.get(url, params=params)
        assert (read.status_code, read.json()) == NOT_FOUND
    route.trigger.assert_not_awaited()
    claim.assert_not_awaited()


async def test_a_cached_absence_is_read_again_once_it_is_a_second_old(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webhooks, "oauth_default_mark", AsyncMock(return_value=None))
    present = _matching("github", default=True)
    load = AsyncMock(return_value=present)
    monkeypatch.setattr(webhooks, "_load_provider_routing", load)
    webhooks._invalidate_provider_routing_cache()
    webhooks._provider_routing_cache["github"] = (time.monotonic() - 2, _matching("github"))
    assert await webhooks._served_provider_routing("github") is present
    load.assert_awaited_once_with("github")
    webhooks._invalidate_provider_routing_cache()


async def test_a_changed_default_ends_the_snapshot_of_every_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process holding the snapshot is not the one that saved: only the shared mark tells it."""
    mark = AsyncMock(return_value="before")
    load = AsyncMock(side_effect=[_matching("github", default=True), _matching("github")])
    monkeypatch.setattr(webhooks, "oauth_default_mark", mark)
    monkeypatch.setattr(webhooks, "_load_provider_routing", load)
    webhooks._invalidate_provider_routing_cache()
    await webhooks._served_provider_routing("github")
    await webhooks._served_provider_routing("github")
    assert load.await_count == 1
    mark.return_value = "after"
    with pytest.raises(HTTPException) as refused:
        await webhooks._served_provider_routing("github")
    assert refused.value.status_code == 404
    assert load.await_count == 2
    webhooks._invalidate_provider_routing_cache()


async def test_a_database_error_is_not_an_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webhooks, "oauth_default_mark", AsyncMock(return_value=None))
    monkeypatch.setattr(webhooks, "_load_provider_routing", AsyncMock(side_effect=TimeoutError("pool")))
    webhooks._invalidate_provider_routing_cache()
    with pytest.raises(TimeoutError):
        await webhooks._served_provider_routing("github")


def test_no_other_catalogued_provider_is_reachable(route: SimpleNamespace) -> None:
    for provider in PROVIDER_CATALOG:
        webhooks._provider_routing_cache[provider] = (time.monotonic(), _matching(provider, default=True))
    reachable = {p for p in PROVIDER_CATALOG if route.client.get(f"/api/hooks/providers/{p}").status_code != 404}
    assert reachable == SERVED


async def test_the_body_is_not_read_for_another_name() -> None:
    request = SimpleNamespace(body=AsyncMock(side_effect=AssertionError("the body was read")))
    with pytest.raises(HTTPException) as refused:
        await webhooks.receive_provider_webhook("microsoft", cast(Any, request))
    assert refused.value.status_code == 404
    request.body.assert_not_awaited()


async def test_a_ctem_source_lists_the_default_app_of_a_served_provider_only() -> None:
    asked: list[list[str]] = []

    async def _execute(statement: Any) -> SimpleNamespace:
        asked.append(next(iter(statement.compile().params.values())))
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=list))

    await ctem_signal_sources._default_apps(cast(Any, SimpleNamespace(execute=_execute)), ("github", "jira", "wiz"))
    assert asked == [["github"]]
