# SPDX-License-Identifier: Apache-2.0

"""The daily cryptographic inventory reads of Wiz and CrowdStrike (#3976, slice 4a).

Recorded answer shapes only (Wiz ``graphSearch`` pages, Falcon external assets): no live tenant.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.integrations import http as http_mod
from app.integrations.providers import crowdstrike as falcon
from app.integrations.providers.crowdstrike import crypto as falcon_crypto
from app.integrations.providers.wiz import crypto as wiz_crypto
from app.integrations.providers.wiz.client import _Graph
from app.services import exposure_findings, integration_tools
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.sources import crypto_schedule, schedule
from app.services.ctem.surface import crypto_store as ctem_crypto_store
from app.services.ctem.surface import crypto_sync as ctem_crypto_sync

ORG = uuid.uuid4()
WIZ_TOKEN = "https://api.us1.app.wiz.io||client-id||client-secret"
FALCON_TOKEN = "us-1||client-id||client-secret"

CERT = {
    "id": "c0ffee00-0000-4000-8000-000000000001",
    "name": "api.acme.io",
    "type": "CERTIFICATE",
    "properties": {
        "externalId": "arn:aws:acm:eu-west-1:111122223333:certificate/AbC-1",
        "keyAlgorithm": "RSA",
        "signatureAlgorithm": "SHA256WITHRSA",
        "keySize": 2048,
        "domainName": "api.acme.io",
        "region": "eu-west-1",
    },
}
KEY = {
    "id": "c0ffee00-0000-4000-8000-000000000002",
    "name": "payments-kms",
    "type": "ENCRYPTION_KEY",
    "properties": {"providerUniqueId": "arn:aws:kms:eu-west-1:111122223333:key/Kk-1", "keySpec": "SYMMETRIC_DEFAULT"},
}
EXTERNAL = {
    "id": "fem-1",
    "dns_domain": {"fqdn": "Portal.Acme.io"},
    "services": [
        {
            "port": 443,
            "transport": "TCP",
            "tls": {"version": "TLSv1.2", "cipher": "ECDHE-RSA-AES128-GCM-SHA256"},
            "certificate": {"public_key_algorithm": "RSA", "public_key_size": 2048, "subject": "portal.acme.io"},
        }
    ],
}


def _page(nodes: list[Any], after: str | None = None) -> dict[str, Any]:
    return {
        "graphSearch": {
            "pageInfo": {"hasNextPage": after is not None, "endCursor": after},
            "nodes": [{"entities": [n]} for n in nodes],
        }
    }


def test_a_wiz_page_gives_the_certificate_and_the_key_on_their_own_cloud_ids() -> None:
    found = wiz_crypto.wiz_components([{"entities": [CERT]}, {"entities": [KEY]}, {"entities": None}])
    by_kind = {c.kind: c for c in found}
    assert by_kind["certificate"].asset_ref == CERT["properties"]["externalId"]
    assert by_kind["certificate"].quantum_vulnerable == "yes"
    assert by_kind["key"].asset_ref == KEY["properties"]["providerUniqueId"]
    assert by_kind["key"].quantum_vulnerable == "no"


async def test_read_wiz_pages_the_crypto_entities_of_every_project(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    pages = [_page([CERT], after="cursor-1"), _page([KEY])]

    async def _query(_self: Any, _q: str, variables: dict[str, Any]) -> tuple[dict[str, Any], str]:
        calls.append(variables)
        return pages[len(calls) - 1], ""

    monkeypatch.setattr(_Graph, "query", _query)
    read = await wiz_crypto.read_crypto(WIZ_TOKEN, client=object())
    assert read.error == "" and len(read.components) == 2
    assert calls[0]["query"]["type"] == ["CERTIFICATE", "ENCRYPTION_KEY"] and calls[0]["projectId"] == "*"
    assert calls[1]["after"] == "cursor-1"


async def test_a_refused_wiz_read_answers_its_error_and_no_component(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _query(_self: Any, _q: str, _v: dict[str, Any]) -> tuple[dict[str, Any], str]:
        return {}, "Wiz refused the read (HTTP 403)"

    monkeypatch.setattr(_Graph, "query", _query)
    read = await wiz_crypto.read_crypto(WIZ_TOKEN, client=object())
    assert read.error.startswith("Wiz refused") and read.components == []


class _Resp:
    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body

    def json(self) -> dict[str, Any]:
        return self._body


async def test_read_crowdstrike_lists_then_reads_the_external_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    async def _token(_base: str, _cid: str, _secret: str) -> tuple[str, int]:
        return "bearer", 1799

    async def _request(_client: Any, _method: str, url: str, *_a: Any, **kw: Any) -> tuple[Any, str]:
        urls.append(url)
        if url.endswith("/fem/queries/external-assets/v1"):
            assert kw["params"]["offset"] == 0
            return _Resp({"resources": ["fem-1"], "meta": {"pagination": {"total": 1}}}), ""
        assert kw["params"]["ids"] == ["fem-1"]
        return _Resp({"resources": [EXTERNAL]}), ""

    monkeypatch.setattr(falcon, "request_falcon_token", _token)
    monkeypatch.setattr(http_mod, "safe_request", _request)
    read = await falcon_crypto.read_crypto(FALCON_TOKEN, client=object())
    assert read.error == ""
    assert urls[0] == "https://api.crowdstrike.com/fem/queries/external-assets/v1"
    assert {c.asset_ref for c in read.components} == {"portal.acme.io"}
    assert {c.kind for c in read.components} == {"protocol", "algorithm", "certificate"}


async def test_a_crowdstrike_read_without_a_token_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _token(_base: str, _cid: str, _secret: str) -> tuple[None, int]:
        return None, 0

    async def _request(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no read without a token")

    monkeypatch.setattr(falcon, "request_falcon_token", _token)
    monkeypatch.setattr(http_mod, "safe_request", _request)
    read = await falcon_crypto.read_crypto(FALCON_TOKEN, client=object())
    assert read.error == "CrowdStrike: authentication failed" and read.components == []


class _Db:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def get(self, _model: Any, ident: Any) -> Any:
        return SimpleNamespace(id=ident, user_id=None)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _wire(
    monkeypatch: pytest.MonkeyPatch, ids: set[str], taken_off: dict[str, set[str]], stored: list[Any]
) -> dict[str, dict[str, Any]]:
    """The connected integrations *ids*, what is stored in *stored*; the run kept per integration."""
    runs: dict[str, dict[str, Any]] = {}

    async def _record(_db: Any, integration_id: str, _provider: str, run: dict[str, Any], *, key: str) -> None:
        assert key == ctem_crypto_sync.RUN_KEY
        runs[integration_id] = run

    async def _connected(_db: Any, providers: tuple[str, ...]) -> dict[str, set[str]]:
        return {providers[0]: ids}

    async def _off(_db: Any, _org: Any) -> dict[str, set[str]]:
        return taken_off

    async def _get_token(*_a: Any, **_k: Any) -> str:
        return WIZ_TOKEN

    async def _store(_db: Any, _org: Any, source: str, components: Any, *, complete: bool) -> dict[str, int]:
        stored.append((source, list(components), complete))
        return {}

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _off)
    monkeypatch.setattr(integration_tools, "_get_token", _get_token)
    monkeypatch.setattr(ctem_crypto_store, "store_inventory", _store)
    monkeypatch.setattr(exposure_findings, "record_run", _record)
    return runs


async def test_every_integration_read_stores_once_as_a_complete_read(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[Any] = []
    one, two = str(uuid.uuid4()), str(uuid.uuid4())
    _wire(monkeypatch, {one, two}, {}, stored)

    async def _reader(_token: str) -> ctem_crypto_sync.CryptoRead:
        return ctem_crypto_sync.CryptoRead(components=wiz_crypto.wiz_components([{"entities": [CERT]}]))

    monkeypatch.setattr(wiz_crypto, "read_crypto", _reader)
    db = _Db()
    counts = await ctem_crypto_sync.sync_provider(db, "wiz", ORG)  # type: ignore[arg-type]
    assert counts == {"read": 2, "failed": 0, "no_account": 0, "components": 2}
    assert len(stored) == 1 and stored[0][0] == "wiz" and stored[0][2] is True and db.commits == 1


async def test_one_integration_unread_stores_a_partial_read_that_erases_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: list[Any] = []
    one, two = sorted([str(uuid.uuid4()), str(uuid.uuid4())])
    _wire(monkeypatch, {one, two}, {}, stored)
    answers = iter([ctem_crypto_sync.CryptoRead(error="Wiz: 502"), ctem_crypto_sync.CryptoRead()])

    async def _reader(_token: str) -> ctem_crypto_sync.CryptoRead:
        return next(answers)

    monkeypatch.setattr(wiz_crypto, "read_crypto", _reader)
    counts = await ctem_crypto_sync.sync_provider(_Db(), "wiz", ORG)  # type: ignore[arg-type]
    assert counts["failed"] == 1 and counts["read"] == 1
    assert stored[0][2] is False


async def test_a_read_cut_by_a_cap_stores_a_partial_read_that_erases_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: list[Any] = []
    _wire(monkeypatch, {str(uuid.uuid4())}, {}, stored)
    components = wiz_crypto.wiz_components([{"entities": [CERT]}])

    async def _reader(_token: str) -> ctem_crypto_sync.CryptoRead:
        return ctem_crypto_sync.CryptoRead(components=components, partial=True)

    monkeypatch.setattr(wiz_crypto, "read_crypto", _reader)
    counts = await ctem_crypto_sync.sync_provider(_Db(), "wiz", ORG)  # type: ignore[arg-type]
    assert counts == {"read": 1, "failed": 0, "no_account": 0, "components": 1}
    assert stored == [("wiz", components, False)]


async def test_every_integration_unread_stores_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[Any] = []
    one = str(uuid.uuid4())
    runs = _wire(monkeypatch, {one}, {}, stored)

    async def _reader(_token: str) -> ctem_crypto_sync.CryptoRead:
        return ctem_crypto_sync.CryptoRead(error="Wiz: 502")

    monkeypatch.setattr(wiz_crypto, "read_crypto", _reader)
    counts = await ctem_crypto_sync.sync_provider(_Db(), "wiz", ORG)  # type: ignore[arg-type]
    assert counts == {"read": 0, "failed": 1, "no_account": 0, "components": 0} and stored == []
    assert runs[one]["error"] == "Wiz: 502" and runs[one]["no_account"] is False


async def test_an_integration_taken_off_the_source_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[Any] = []
    one = str(uuid.uuid4())
    _wire(monkeypatch, {one}, {"crowdstrike:sync": {one}}, stored)

    async def _reader(_token: str) -> ctem_crypto_sync.CryptoRead:
        raise AssertionError("an excluded integration is never read")

    monkeypatch.setattr(falcon_crypto, "read_crypto", _reader)
    counts = await ctem_crypto_sync.sync_provider(_Db(), "crowdstrike", ORG)  # type: ignore[arg-type]
    assert counts == {"read": 0, "failed": 0, "no_account": 0, "components": 0}
    assert stored == [("crowdstrike", [], True)]


async def test_the_pass_starts_each_provider_once_its_slot_is_free(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    slots: list[str] = []

    async def _slot(key: str, _s: int) -> bool:
        slots.append(key.removeprefix("ctem:crypto-sync:"))
        return key == "ctem:crypto-sync:wiz"

    async def _run(_read: Any, _paths: Any) -> None:
        return None

    monkeypatch.setattr(schedule, "take_slot", _slot)
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {}))
    monkeypatch.setattr(schedule, "run_now", _run)
    assert await crypto_schedule.scheduled_pass() == ["wiz"]
    assert slots == ["wiz", "crowdstrike", "cloudflare", "openaev"]


async def test_the_pass_never_runs_on_copilot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True), raising=False)
    assert await crypto_schedule.scheduled_pass() == []
