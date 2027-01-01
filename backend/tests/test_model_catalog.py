"""The model catalog read from a GitHub file (``app.llm.model_catalog``).

The platform ships no copy of LiteLLM's model map: an administrator names the
GitHub file, the scheduler and "Sync now" read it, the projection is kept in the
``model_catalog`` row and every process holds it in memory, where the router and
the token-limit chains read it.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.llm import model_catalog, model_limits, router

_MAP = {
    "sample_spec": {"mode": "chat", "max_tokens": "LEGACY parameter"},
    "acme-chat-1": {
        "litellm_provider": "acme",
        "mode": "chat",
        "max_input_tokens": 300_000,
        "max_output_tokens": 48_000,
        "input_cost_per_token": 1e-6,
    },
    "acme/acme-vectors-1": {"litellm_provider": "acme", "mode": "embedding", "max_input_tokens": 8191},
}


# -- The URL an administrator gives ------------------------------------------------


@pytest.mark.parametrize(
    ("url", "raw"),
    [
        (
            "https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json",
            "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json",
        ),
        (
            "https://github.com/acme/prices/raw/v1.2/data/litellm/map.json",
            "https://raw.githubusercontent.com/acme/prices/v1.2/data/litellm/map.json",
        ),
        (
            "  https://raw.githubusercontent.com/acme/prices/main/map.json  ",
            "https://raw.githubusercontent.com/acme/prices/main/map.json",
        ),
        (
            "https://github.com/acme/prices/blob/main/My%20Prices.json",
            "https://raw.githubusercontent.com/acme/prices/main/My%20Prices.json",
        ),
    ],
)
def test_a_github_file_url_reads_as_its_raw_url(url, raw):
    assert model_catalog.raw_file_url(url) == raw


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json",
        "https://example.com/BerriAI/litellm/main/model_prices_and_context_window.json",
        "https://github.com/BerriAI/litellm",
        "https://github.com/BerriAI/litellm/tree/main/litellm",
        "https://github.com/BerriAI/litellm/blob/main/README.md",
        "https://raw.githubusercontent.com/BerriAI/litellm/main/f.json?token=x",
        "https://user@raw.githubusercontent.com/BerriAI/litellm/main/f.json",
        "https://raw.githubusercontent.com:8443/BerriAI/litellm/main/f.json",
        "https://raw.githubusercontent.com/BerriAI/litellm/main/../f.json",
        "https://github.com.evil.example/BerriAI/litellm/blob/main/f.json",
        "",
    ],
)
def test_anything_but_a_github_json_file_is_refused(url):
    with pytest.raises(model_catalog.ModelCatalogSourceError):
        model_catalog.raw_file_url(url)


def test_the_deployment_names_the_default_file(monkeypatch):
    monkeypatch.setattr(model_catalog.settings, "model_prices_git_sync_url", "")
    assert model_catalog.default_source_url() == model_catalog.DEFAULT_SOURCE_URL
    # The built-in default is a GitHub file the parser reads.
    assert model_catalog.raw_file_url(model_catalog.DEFAULT_SOURCE_URL).startswith("https://raw.githubusercontent.com/")
    monkeypatch.setattr(model_catalog.settings, "model_prices_git_sync_url", "https://github.com/a/b/blob/c/d.json")
    assert model_catalog.default_source_url() == "https://github.com/a/b/blob/c/d.json"


# -- What is kept ------------------------------------------------------------------


def test_the_projection_keeps_the_runtime_fields_only():
    projected = model_catalog.project(_MAP)

    assert projected == {
        "acme-chat-1": {"mode": "chat", "max_input_tokens": 300_000, "max_output_tokens": 48_000},
        "acme/acme-vectors-1": {"mode": "embedding", "max_input_tokens": 8191},
    }


def test_a_litellm_map_is_told_from_another_json():
    assert model_catalog.looks_like_litellm_map(_MAP)
    assert not model_catalog.looks_like_litellm_map({"schema_version": "1", "prices": []})
    assert not model_catalog.looks_like_litellm_map([1, 2])


# -- Reading the file --------------------------------------------------------------


def _serve(monkeypatch, handler):
    real = httpx.AsyncClient

    def _client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("mounts", None)
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(model_catalog, "egress_client", _client)


@pytest.mark.asyncio
async def test_the_file_is_read_and_hashed(monkeypatch):
    body = json.dumps(_MAP).encode()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=body)

    _serve(monkeypatch, handler)
    raw, sha256 = await model_catalog.fetch_source("https://raw.githubusercontent.com/a/b/main/f.json")

    assert seen == ["https://raw.githubusercontent.com/a/b/main/f.json"]
    assert raw["acme-chat-1"]["mode"] == "chat"
    assert len(sha256) == 64


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "says"),
    [
        (httpx.Response(404), "no file"),
        (httpx.Response(500), "answered 500"),
        (httpx.Response(200, content=b"<html>"), "not valid JSON"),
        (httpx.Response(200, content=b'{"prices": []}'), "not a LiteLLM model map"),
        (httpx.Response(301, headers={"Location": "https://elsewhere.example/f.json"}), "answered 301"),
    ],
)
async def test_a_file_that_is_no_catalog_is_refused(monkeypatch, response, says):
    _serve(monkeypatch, lambda request: response)

    with pytest.raises(model_catalog.ModelCatalogSourceError, match=says):
        await model_catalog.fetch_source("https://raw.githubusercontent.com/a/b/main/f.json")


@pytest.mark.asyncio
async def test_a_file_over_the_cap_is_refused(monkeypatch):
    monkeypatch.setattr(model_catalog, "MAX_FILE_BYTES", 64)
    _serve(monkeypatch, lambda request: httpx.Response(200, content=json.dumps(_MAP).encode()))

    with pytest.raises(model_catalog.ModelCatalogSourceError, match="over"):
        await model_catalog.fetch_source("https://raw.githubusercontent.com/a/b/main/f.json")


@pytest.mark.asyncio
async def test_github_out_of_reach_is_said(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    _serve(monkeypatch, handler)

    with pytest.raises(model_catalog.ModelCatalogSourceError, match="could not be reached"):
        await model_catalog.fetch_source("https://raw.githubusercontent.com/a/b/main/f.json")


# -- Storing it, and every process reading it --------------------------------------


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        return self._value


class _Session:
    """A session over the one ``model_catalog`` row, enough for the module's reads and writes."""

    def __init__(self, store: SimpleNamespace) -> None:
        self.store = store

    async def execute(self, statement: Any) -> _Result:
        if statement.is_insert:  # INSERT ... ON CONFLICT DO NOTHING on the singleton
            if self.store.row is None:
                self.store.row = SimpleNamespace(
                    source_url=None, content_sha256=None, entries=None, model_count=0, last_error=None
                )
            return _Result(None)
        column = statement.column_descriptions[0]
        if column["name"] == "ModelCatalog":
            return _Result(self.store.row)
        return _Result(getattr(self.store.row, column["name"]) if self.store.row is not None else None)

    async def commit(self) -> None:
        self.store.commits += 1


@pytest.fixture
def stored(monkeypatch):
    store = SimpleNamespace(row=None, commits=0)

    @asynccontextmanager
    async def _session():
        yield _Session(store)

    monkeypatch.setattr("app.core.database.async_session", _session)
    return store


@pytest.mark.asyncio
async def test_a_url_becomes_the_source_once_read(monkeypatch, stored):
    _serve(monkeypatch, lambda request: httpx.Response(200, content=json.dumps(_MAP).encode()))

    pull = await model_catalog.pull_model_catalog("https://github.com/acme/prices/blob/main/map.json")

    row = stored.row
    assert row.source_url == "https://github.com/acme/prices/blob/main/map.json"
    assert row.fetched_from == "https://raw.githubusercontent.com/acme/prices/main/map.json"
    assert row.model_count == 2 and row.entries["acme-chat-1"]["max_input_tokens"] == 300_000
    assert row.last_error is None and pull.changed
    # And this process reads it at once.
    assert model_catalog.entries()["acme-chat-1"]["mode"] == "chat"

    again = await model_catalog.pull_model_catalog()
    assert not again.changed


@pytest.mark.asyncio
async def test_a_url_that_cannot_be_read_is_not_saved(monkeypatch, stored):
    stored.row = SimpleNamespace(source_url=None, last_error=None, last_attempt_at=None)
    _serve(monkeypatch, lambda request: httpx.Response(404))

    with pytest.raises(model_catalog.ModelCatalogSourceError):
        await model_catalog.pull_model_catalog("https://github.com/acme/prices/blob/main/map.json")

    assert stored.row.source_url is None and stored.row.last_error is None


@pytest.mark.asyncio
async def test_a_scheduled_read_that_fails_is_recorded_and_keeps_the_catalog(monkeypatch, stored):
    _serve(monkeypatch, lambda request: httpx.Response(200, content=json.dumps(_MAP).encode()))
    await model_catalog.pull_model_catalog()
    _serve(monkeypatch, lambda request: httpx.Response(503))

    with pytest.raises(model_catalog.ModelCatalogSourceError):
        await model_catalog.pull_model_catalog()

    assert "503" in stored.row.last_error
    assert stored.row.model_count == 2
    assert "acme-chat-1" in model_catalog.entries()


@pytest.mark.asyncio
async def test_choosing_the_default_file_is_what_has_it_read_on_the_schedule(
    monkeypatch: pytest.MonkeyPatch, stored: Any
) -> None:
    """#7563: LiteLLM's file is stored as named, so the scheduler reads it; the deployment's own stays NULL."""
    monkeypatch.setattr(model_catalog.settings, "model_prices_git_sync_url", "")
    _serve(monkeypatch, lambda request: httpx.Response(200, content=json.dumps(_MAP).encode()))

    await model_catalog.pull_model_catalog(model_catalog.DEFAULT_SOURCE_URL)
    assert stored.row.source_url == model_catalog.DEFAULT_SOURCE_URL

    own = "https://github.com/acme/prices/blob/main/prices.json"
    monkeypatch.setattr("app.llm.model_catalog.settings.model_prices_git_sync_url", own)
    await model_catalog.pull_model_catalog(own)
    assert stored.row.source_url is None


@pytest.mark.asyncio
async def test_sync_now_without_an_address_has_the_default_file_read_on_the_schedule(
    monkeypatch: pytest.MonkeyPatch, stored: Any
) -> None:
    """#7563: an administrator's read stores LiteLLM's file as the source; a read nobody chose does not."""
    monkeypatch.setattr(model_catalog.settings, "model_prices_git_sync_url", "")
    _serve(monkeypatch, lambda request: httpx.Response(200, content=json.dumps(_MAP).encode()))

    await model_catalog.pull_model_catalog()
    assert stored.row.source_url is None
    assert await model_catalog.source_configured() is False

    await model_catalog.pull_model_catalog(chosen=True)
    assert stored.row.source_url == model_catalog.DEFAULT_SOURCE_URL
    assert await model_catalog.source_configured() is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_url", "shown"),
    [
        (None, None),
        (model_catalog.DEFAULT_SOURCE_URL, None),
        ("https://github.com/acme/p/blob/main/m.json", "https://github.com/acme/p/blob/main/m.json"),
    ],
    ids=["none", "default", "own"],
)
async def test_the_status_names_a_source_only_when_it_is_not_the_default(
    monkeypatch: pytest.MonkeyPatch, stored_url: str | None, shown: str | None
) -> None:
    """#7563: after Sync now on the default file, the page has no other file to go back from."""
    from app.api.v1 import settings as settings_api

    row = SimpleNamespace(
        source_url=stored_url, fetched_from=None, fetched_at=None, model_count=0, last_attempt_at=None, last_error=None
    )

    async def _row(_db: Any) -> Any:
        return row

    async def _configured() -> bool:
        return stored_url is not None

    monkeypatch.setattr(model_catalog.settings, "model_prices_git_sync_url", "")
    monkeypatch.setattr(model_catalog, "load_row", _row)
    monkeypatch.setattr(model_catalog, "source_configured", _configured)

    db: Any = object()
    status = await settings_api._model_catalog_status(db)

    assert status.source_url == shown
    assert status.default_source_url == model_catalog.DEFAULT_SOURCE_URL
    assert status.scheduled is (stored_url is not None)


@pytest.mark.asyncio
async def test_sync_now_keeps_the_source_already_there(monkeypatch: pytest.MonkeyPatch, stored: Any) -> None:
    own = "https://github.com/acme/prices/blob/main/prices.json"
    _serve(monkeypatch, lambda request: httpx.Response(200, content=json.dumps(_MAP).encode()))

    monkeypatch.setattr(model_catalog.settings, "model_prices_git_sync_url", own)
    await model_catalog.pull_model_catalog(chosen=True)
    assert stored.row.source_url is None

    monkeypatch.setattr(model_catalog.settings, "model_prices_git_sync_url", "")
    stored.row.source_url = own
    await model_catalog.pull_model_catalog(chosen=True)
    assert stored.row.source_url == own


@pytest.mark.asyncio
async def test_another_process_loads_the_catalog_when_it_changes(stored):
    stored.row = SimpleNamespace(content_sha256="other-process", entries=model_catalog.project(_MAP))

    assert await model_catalog.refresh_model_catalog() is True
    assert model_catalog.current_sha256() == "other-process"
    assert "acme/acme-vectors-1" in model_catalog.entries()
    # Unchanged: nothing is reloaded.
    assert await model_catalog.refresh_model_catalog() is False


@pytest.mark.asyncio
async def test_no_stored_catalog_leaves_the_process_s_own(stored):
    before = model_catalog.entries()

    assert await model_catalog.refresh_model_catalog() is False
    assert model_catalog.entries() is before


# -- Its readers -------------------------------------------------------------------


def test_the_router_follows_the_installed_catalog():
    model_catalog.install({}, "empty")
    assert not router.is_embedding_model("acme-vectors-1")
    assert router.is_chat_capable_model("acme-vectors-1")  # unknown: fails open

    model_catalog.install(model_catalog.project(_MAP), "acme")

    assert router.is_embedding_model("acme-vectors-1")
    assert not router.is_chat_capable_model("acme/acme-vectors-1")


def test_the_token_limits_follow_the_installed_catalog():
    model_catalog.install(model_catalog.project(_MAP), "acme")

    assert model_limits.resolve_snapshot_context_window("acme-chat-1") == 300_000
    assert model_limits.resolve_snapshot_max_output_tokens("acme-chat-1") == 48_000

    model_catalog.install({}, "empty")

    assert model_limits.resolve_snapshot_context_window("acme-chat-1") is None


def test_installing_the_same_file_twice_keeps_the_generation():
    model_catalog.install({"a": {"mode": "chat"}}, "same")
    generation = model_catalog.generation()

    model_catalog.install({"a": {"mode": "chat"}}, "same")

    assert model_catalog.generation() == generation


# -- Settings > Model pricing --------------------------------------------------------


class _Db:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_sync_now_reads_the_file_syncs_its_prices_and_audits(monkeypatch):
    from app.api.v1 import settings as settings_api
    from app.services.tracing.price_loader import CatalogPriceSync

    calls: list[tuple[str | None, bool]] = []
    audits: list[str] = []

    async def _sync(db, *, url=None, chosen=False):
        calls.append((url, chosen))
        return CatalogPriceSync(
            fetched_from="https://raw.githubusercontent.com/acme/p/main/m.json",
            model_count=7,
            changed=True,
            synced_count=5,
            skipped_custom_count=1,
        )

    async def _audit(db, **kwargs):
        audits.append(kwargs["summary"])

    async def _timestamp(db):
        return None

    monkeypatch.setattr(settings_api, "sync_model_catalog_prices", _sync)
    monkeypatch.setattr(settings_api, "log_audit", _audit)
    monkeypatch.setattr(settings_api, "_current_pricing_timestamp", _timestamp)
    db = _Db()

    response = await settings_api.sync_model_pricing_from_catalog_source(
        settings_api.ModelCatalogSyncRequest(source_url="  https://github.com/acme/p/blob/main/m.json "),
        request=None,
        user=SimpleNamespace(),
        db=db,
    )

    assert calls == [("https://github.com/acme/p/blob/main/m.json", True)]
    assert (response.synced_count, response.skipped_custom_count) == (5, 1)
    assert response.source_path.endswith("/m.json")
    assert "7 models" in audits[0] and db.commits == 1


@pytest.mark.asyncio
async def test_sync_now_answers_400_with_why_the_file_could_not_be_read(monkeypatch):
    from fastapi import HTTPException

    from app.api.v1 import settings as settings_api

    async def _sync(db, *, url=None, chosen=False):
        raise model_catalog.ModelCatalogSourceError("GitHub has no file at x (404).")

    monkeypatch.setattr(settings_api, "sync_model_catalog_prices", _sync)

    with pytest.raises(HTTPException) as caught:
        await settings_api.sync_model_pricing_from_catalog_source(
            settings_api.ModelCatalogSyncRequest(source_url=None), request=None, user=SimpleNamespace(), db=_Db()
        )

    assert caught.value.status_code == 400 and "404" in caught.value.detail
