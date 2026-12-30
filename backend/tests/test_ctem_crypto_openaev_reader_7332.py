# SPDX-License-Identifier: Apache-2.0

"""The OpenAEV cryptographic inventory is read as an identity OpenAEV accepts (#7332, with #4292).

No database, no network: the identities, their connections and OpenAEV's answers are stubbed.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.integrations import http as http_mod
from app.integrations.providers import cloudflare, crowdstrike
from app.integrations.providers.cloudflare import crypto as cloudflare_crypto
from app.integrations.providers.crowdstrike import crypto as crowdstrike_crypto
from app.integrations.providers.openaev import _common
from app.integrations.providers.openaev import crypto as openaev_crypto
from app.integrations.providers.wiz import crypto as wiz_crypto
from app.integrations.providers.wiz.client import _Graph
from app.services import exposure_findings, integration_tools
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.surface import crypto_store, crypto_sync

INTEGRATION = "6f9619ff-8b86-4d01-b42d-00cf4fc964ff"
ORG = uuid.UUID("6f9619ff-8b86-4d01-b42d-00cf4fc964aa")
REFUSED = "OpenAEV authentication failed (HTTP 401)"


class _Page:
    def json(self) -> dict[str, Any]:
        return {"content": [], "last": True}


@pytest.fixture
def openaev(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """One connected OpenAEV: ``ids`` tried in order, ``answers`` the error OpenAEV gives each of them."""
    state = SimpleNamespace(ids=[INTEGRATION], readers=["owner", "admin"], answers={}, calls=[], runs=[], stored=[])

    async def _readers(_integration_id: str) -> tuple[str, list[str | None]]:
        return "OpenAEV", list(state.readers)

    async def _connection(_integration_id: str, user_id: str | None) -> tuple[str, Any] | None:
        return ("https://aev.example", {"as": user_id}) if user_id in state.answers else None

    async def _api(_base: str, headers: Any, _method: str, _path: str, _action: str, **_kw: Any) -> Any:
        state.calls.append(headers["as"])
        error = state.answers[headers["as"]]
        return (None, error) if error else (_Page(), None)

    async def _connected(_db: Any, providers: tuple[str, ...]) -> dict[str, set[str]]:
        return {providers[0]: set(state.ids)}

    async def _off(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {}

    async def _no_token(*_a: Any, **_k: Any) -> None:
        return None

    async def _record(_db: Any, integration_id: str, provider: str, run: dict[str, Any], *, key: str) -> None:
        state.runs.append((integration_id, provider, key, run["error"], run["reason"]))

    async def _store(_db: Any, _org: Any, source: str, _components: Any, *, complete: bool) -> dict[str, int]:
        state.stored.append((source, complete))
        return {}

    monkeypatch.setattr(events, "_readers", _readers)
    monkeypatch.setattr(events, "reader_connection", _connection)
    monkeypatch.setattr(events, "_ACCEPTED_READER", {})
    monkeypatch.setattr(_common, "_api", _api)
    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _off)
    monkeypatch.setattr(integration_tools, "_get_token", _no_token)
    monkeypatch.setattr(exposure_findings, "record_run", _record)
    monkeypatch.setattr(crypto_store, "store_inventory", _store)
    return state


class _Db:
    async def get(self, _model: Any, ident: Any) -> Any:
        return SimpleNamespace(id=ident, user_id=None)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


async def _sync() -> dict[str, int]:
    return await crypto_sync.sync_provider(_Db(), "openaev", ORG)  # type: ignore[arg-type]


async def test_the_inventory_is_read_as_another_identity_when_the_owner_has_no_account(openaev: Any) -> None:
    openaev.answers = {"owner": REFUSED, "admin": ""}
    counts = await _sync()
    assert counts == {"read": 1, "failed": 0, "no_account": 0, "components": 0}
    assert openaev.calls[0] == "owner" and set(openaev.calls[1:]) == {"admin"}
    assert openaev.runs == [(INTEGRATION, "openaev", crypto_sync.RUN_KEY, "", "")]
    assert openaev.stored == [("openaev", True)]
    # The identity OpenAEV accepted is kept, for the next read to try first.
    assert events._ACCEPTED_READER == {INTEGRATION: "admin"}


async def test_no_identity_accepted_is_one_reason_on_the_source_and_no_failed_pass(openaev: Any) -> None:
    openaev.answers = {"owner": REFUSED, "admin": REFUSED}
    counts = await _sync()
    # Not a failure: the daily slot is kept, so OpenAEV is not asked again within the hour.
    assert counts == {"read": 0, "failed": 0, "no_account": 1, "components": 0}
    [(_, _, _, error, reason)] = openaev.runs
    assert error == "OpenAEV refused every account tried (2)" and reason == "no_account"
    # Nothing read, nothing erased.
    assert openaev.stored == []


async def test_no_credential_at_all_is_said_without_a_call(openaev: Any) -> None:
    counts = await _sync()
    assert counts["no_account"] == 1 and openaev.calls == []
    assert openaev.runs[0][3] == "no account can read OpenAEV"


async def test_an_openaev_that_is_down_is_a_failed_read_and_tries_nobody_else(openaev: Any) -> None:
    openaev.answers = {"owner": "OpenAEV server error (HTTP 502)", "admin": ""}
    counts = await _sync()
    assert counts["failed"] == 1 and counts["no_account"] == 0
    assert set(openaev.calls) == {"owner"} and openaev.stored == []


async def test_no_exception_class_name_reaches_the_page_of_a_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """An exception is an "unexpected error" on the page, for every reader; its class name is in the logs only."""

    async def _boom(*_a: Any, **_k: Any) -> Any:
        raise KeyError("resources")

    async def _bearer(*_a: Any) -> tuple[str, int]:
        return "bearer", 60

    monkeypatch.setattr(_common, "_api", _boom)
    monkeypatch.setattr(events, "_readers", _boom)
    monkeypatch.setattr(cloudflare, "cloudflare_get", _boom)
    monkeypatch.setattr(crowdstrike, "request_falcon_token", _bearer)
    monkeypatch.setattr(http_mod, "safe_request", _boom)
    monkeypatch.setattr(_Graph, "query", _boom)
    reads = [
        await openaev_crypto.read_crypto("https://aev.example||token"),
        await openaev_crypto.read_integration(INTEGRATION),
        await cloudflare_crypto.read_crypto("token", client=object()),
        await crowdstrike_crypto.read_crypto("https://api.crowdstrike.com||id||secret", client=object()),
        await wiz_crypto.read_crypto("https://api.wiz.example||id||secret", client=object()),
    ]
    assert [(read.error, read.reason) for read in reads] == [("unexpected error", "unexpected")] * 5


async def test_a_dropped_connection_without_a_text_is_an_unexpected_error(openaev: Any) -> None:
    # The shared request helper words such an exception by its class name.
    dropped = http_mod.format_network_error(httpx.ReadError(""), "OpenAEV", "search atomic testings")
    assert dropped.endswith("ReadError")
    openaev.answers = {"owner": dropped}
    counts = await _sync()
    assert counts["failed"] == 1 and openaev.stored == []
    assert openaev.runs[0][3:] == ("unexpected error", "unexpected")


async def test_a_module_that_is_not_connected_is_never_called(openaev: Any) -> None:
    openaev.ids = []
    counts = await _sync()
    assert counts == {"read": 0, "failed": 0, "no_account": 0, "components": 0}
    assert openaev.calls == [] and openaev.runs == []
