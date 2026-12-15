"""An integration feeding a platform LLM provider: the key follower and the shared console routes.

``integration_llm_provider.credential_follower`` keeps the credential of every
config an integration feeds in step with it (OpenRouter, Abliteration, MeraGPT);
``api/v1/integration_llm_feed`` is what the Abliteration and MeraGPT consoles
link, re-model and unlink through. Abliteration feeds on its Project API key,
never on the Admin API key its console reads the organization with.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from app.api.deps import require_admin
from app.api.v1 import abliteration as abliteration_console
from app.api.v1 import integration_llm_feed as feed_routes
from app.api.v1 import meragpt as meragpt_console
from app.api.v1.schemas.integration_llm_feed import (LinkProviderRequest,
                                                     ProviderModelsRequest)
from app.core.security import decrypt_stored_value, encrypt_value
from app.integrations import lifecycle
from app.llm.abliteration_provider import AbliterationProvider
from app.llm.router import PROVIDER_MAP
from app.services import abliteration_llm_provider as abliteration_feed
from app.services import integration_llm_provider as feeds
from app.services import meragpt_llm_provider as meragpt_feed
from fastapi import HTTPException
from fastapi.routing import APIRoute


def _integration(**fields) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "name": "Account",
        "provider": "meragpt",
        "is_company_managed": True,
        "api_key_enc": encrypt_value("mg-live-new"),
        "extra_config_enc": None,
    }
    return SimpleNamespace(**{**base, **fields})


def _config(key: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        provider="meragpt",
        display_name=None,
        api_key_enc=encrypt_value(key),
        source_integration_id=None,
    )


class _AfterCommit:
    def __init__(self) -> None:
        self.calls: list = []

    def add(self, call) -> None:
        self.calls.append(call)


def _update() -> SimpleNamespace:
    return SimpleNamespace(actor=SimpleNamespace(id=uuid.uuid4()), request=None, after_commit=_AfterCommit())


@pytest.fixture
def audits(monkeypatch) -> list[dict]:
    recorded: list[dict] = []

    async def _log_audit(db, **kwargs):
        recorded.append(kwargs)

    monkeypatch.setattr(feeds, "log_audit", _log_audit)
    return recorded


def _fed(monkeypatch, configs: list) -> None:
    async def _linked(db, integration_id):
        return configs

    monkeypatch.setattr(feeds, "linked_configs", _linked)


# ---------------------------------------------------------------------------
# The key follower
# ---------------------------------------------------------------------------


async def test_a_replaced_key_is_copied_into_the_fed_config(monkeypatch, audits):
    config = _config("mg-live-old")
    _fed(monkeypatch, [config])
    update = _update()

    await meragpt_feed._on_integration_update(None, _integration(), update)

    assert decrypt_stored_value(config.api_key_enc) == "mg-live-new"
    assert len(audits) == 1 and audits[0]["entity_id"] == config.id
    assert update.after_commit.calls == [feeds.drop_provider_cache]


async def test_an_unchanged_key_writes_nothing(monkeypatch, audits):
    config = _config("mg-live-new")
    before = config.api_key_enc
    _fed(monkeypatch, [config])
    update = _update()

    await meragpt_feed._on_integration_update(None, _integration(), update)

    assert config.api_key_enc == before and audits == [] and update.after_commit.calls == []


async def test_an_unreadable_stored_key_is_replaced(monkeypatch, audits):
    config = _config("x")
    config.api_key_enc = "not-a-fernet-token"
    _fed(monkeypatch, [config])

    await meragpt_feed._on_integration_update(None, _integration(), _update())

    assert decrypt_stored_value(config.api_key_enc) == "mg-live-new"


async def test_a_personal_integration_stops_feeding_and_the_config_keeps_its_key(monkeypatch, audits):
    config = _config("mg-live-old")
    config.source_integration_id = uuid.uuid4()
    _fed(monkeypatch, [config])

    await meragpt_feed._on_integration_update(None, _integration(is_company_managed=False), _update())

    assert config.source_integration_id is None
    assert decrypt_stored_value(config.api_key_enc) == "mg-live-old"


async def test_abliteration_follows_the_project_key_not_the_admin_key(monkeypatch, audits):
    config = _config("ak_old")
    _fed(monkeypatch, [config])
    integration = _integration(
        provider="abliteration",
        api_key_enc=encrypt_value("admin-key"),
        extra_config_enc=encrypt_value(json.dumps({"project_api_key": " ak_new "})),
    )

    await abliteration_feed._on_integration_update(None, integration, _update())

    assert decrypt_stored_value(config.api_key_enc) == "ak_new"


def test_abliteration_refuses_to_feed_without_a_project_key():
    integration = _integration(provider="abliteration", api_key_enc=encrypt_value("admin-key"))
    assert feeds.link_refusal(abliteration_feed.FEED, integration) == abliteration_feed.NO_PROJECT_KEY
    with pytest.raises(feeds.LinkRefusedError):
        abliteration_feed.FEED.stored_credential(integration)


def test_a_personal_integration_never_feeds_the_platform():
    refusal = feeds.link_refusal(meragpt_feed.FEED, _integration(is_company_managed=False))
    assert refusal is not None and "company-managed" in refusal


def test_importing_the_integrations_api_registers_every_key_follower():
    import app.api.v1.integrations  # noqa: F401

    assert lifecycle._ON_UPDATE["abliteration"] is abliteration_feed._on_integration_update
    assert lifecycle._ON_UPDATE["meragpt"] is meragpt_feed._on_integration_update


def test_a_feed_without_a_copied_credential_has_no_follower():
    feed = feeds.IntegrationFeed(
        integration_provider="x", llm_provider="x", label="X", refusal=lambda i: None, stored_credential=lambda i: "x"
    )
    with pytest.raises(ValueError):
        feeds.credential_follower(feed)


# ---------------------------------------------------------------------------
# The shared console routes
# ---------------------------------------------------------------------------


def _catalog(models: dict):
    async def load():
        return models

    return load


async def test_a_model_outside_the_catalog_is_refused(monkeypatch):
    with pytest.raises(HTTPException) as raised:
        await feed_routes.link(
            None,
            meragpt_feed.FEED,
            integration=_integration(),
            body=LinkProviderRequest(available_models=["made-up-1"]),
            catalog=_catalog({"restyler-1": {"context_length": 4096}}),
            user=SimpleNamespace(is_admin=True),
            request=None,
        )
    assert raised.value.status_code == 422


async def test_creating_needs_one_model_at_least():
    with pytest.raises(HTTPException) as raised:
        await feed_routes.link(
            None,
            meragpt_feed.FEED,
            integration=_integration(),
            body=LinkProviderRequest(),
            catalog=_catalog({}),
            user=SimpleNamespace(is_admin=True),
            request=None,
        )
    assert raised.value.status_code == 422


async def test_a_created_provider_takes_the_catalog_windows_and_a_default(monkeypatch):
    created: dict = {}

    async def _create(db, feed, **kwargs):
        created.update(kwargs)
        return "created"

    monkeypatch.setattr(feeds, "create_linked_provider", _create)
    answer = await feed_routes.link(
        None,
        meragpt_feed.FEED,
        integration=_integration(),
        body=LinkProviderRequest(available_models=["restyler-1", "decider-1"]),
        catalog=_catalog({"restyler-1": {"context_length": 4096}, "decider-1": {"context_length": 32768}}),
        user=SimpleNamespace(is_admin=True),
        request=None,
    )
    assert answer == "created"
    assert created["default_model"] == "restyler-1"
    assert created["context_windows"] == {"restyler-1": 4096, "decider-1": 32768}


async def test_a_refused_integration_is_a_409_before_the_catalog_is_read():
    async def _never():
        raise AssertionError("the catalog must not be read")

    with pytest.raises(HTTPException) as raised:
        await feed_routes.update_models(
            None,
            meragpt_feed.FEED,
            integration=_integration(is_company_managed=False),
            config_id=str(uuid.uuid4()),
            body=ProviderModelsRequest(available_models=["restyler-1"]),
            catalog=_never,
            user=SimpleNamespace(is_admin=True),
            request=None,
        )
    assert raised.value.status_code == 409


def _dependency_calls(route: APIRoute) -> set:
    calls, stack = set(), list(route.dependant.dependencies)
    while stack:
        dependency = stack.pop()
        calls.add(dependency.call)
        stack.extend(dependency.dependencies)
    return calls


@pytest.mark.parametrize("console", [abliteration_console, meragpt_console])
def test_only_an_admin_feeds_the_platform_provider(console):
    routes = [r for r in console.router.routes if isinstance(r, APIRoute) and "/llm-provider" in r.path]
    assert len(routes) == 3
    for route in routes:
        assert require_admin in _dependency_calls(route), route.path


# ---------------------------------------------------------------------------
# The Abliteration LLM provider
# ---------------------------------------------------------------------------


async def test_the_abliteration_provider_lists_the_models_the_project_may_use(monkeypatch):
    assert PROVIDER_MAP["abliteration"] is AbliterationProvider
    provider = AbliterationProvider(api_key="ak_test")

    async def _entries():
        return [
            {"id": "model-b", "access": {"available": True, "locked": False}, "output_modalities": ["text"]},
            {"id": "model-a", "access": {"available": True}},
            {"id": "locked", "access": {"available": True, "locked": True}},
            {"id": "image-only", "output_modalities": ["image"]},
        ]

    monkeypatch.setattr(provider, "_list_model_entries", _entries)
    assert await provider.list_models() == ["model-a", "model-b"]
    assert AbliterationProvider.base_url == "https://api.abliteration.ai/v1"
