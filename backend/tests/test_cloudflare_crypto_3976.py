# SPDX-License-Identifier: Apache-2.0

"""The Cloudflare provider and its daily cryptographic inventory read (#3976, slice 4b).

Recorded answer shapes of the Cloudflare API v4 envelope only: no live account.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.integrations.providers import cloudflare
from app.integrations.providers.cloudflare import crypto as cloudflare_crypto
from app.services import integration_tools
from app.services.ctem.signals.signal_sources import CRYPTO_READERS
from app.services.ctem.surface import crypto_sync as ctem_crypto_sync

TOKEN = "cf-api-token"
ZONE = {"id": "z1", "name": "Acme.io.", "status": "active", "plan": {"name": "Pro"}}
SETTINGS = {
    "success": True,
    "result": [
        {"id": "min_tls_version", "value": "1.0"},
        {"id": "tls_1_3", "value": "on"},
        {"id": "ssl", "value": "full"},
    ],
}
PACKS = {
    "success": True,
    "result": [
        {
            "id": "p1",
            "type": "universal",
            "status": "active",
            "hosts": ["acme.io", "*.acme.io"],
            "certificates": [
                {"signature": "ECDSAWithSHA256", "issuer": "GoogleTrust", "hosts": ["acme.io", "*.acme.io"]}
            ],
        }
    ],
}


class _Resp:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


def _router(answers: dict[str, Any], seen: list[tuple[str, dict[str, Any]]]):
    async def _request(_client: Any, _method: str, url: str, *_a: Any, **kw: Any) -> tuple[Any, str | None]:
        path = url.removeprefix(cloudflare.CLOUDFLARE_API)
        seen.append((path, kw.get("params") or {}))
        assert kw["headers"]["Authorization"] == f"Bearer {TOKEN}"
        answer = answers[path]
        if isinstance(answer, str):
            return None, answer
        return _Resp(answer), None

    return _request


def test_the_provider_is_catalogued_with_its_tools_and_logo() -> None:
    entry = PROVIDER_CATALOG["cloudflare"]
    assert entry["logo"] == "/logos/cloudflare.svg" and entry["auth_type"] == "api_key"
    assert integration_tools.PROVIDER_TOOLS["cloudflare"] is cloudflare.build_tools
    assert CRYPTO_READERS["cloudflare"] == cloudflare_crypto.__name__


def test_the_tools_are_reads_only() -> None:
    registered: dict[str, Any] = {}

    class _Executor:
        def register(self, name: str, fn: Any) -> None:
            registered[name] = fn

    tools = cloudflare.build_tools(TOKEN, _Executor())  # type: ignore[arg-type]
    assert {t.name for t in tools} == {
        "list_cloudflare_zones",
        "get_cloudflare_zone_tls",
        "list_cloudflare_certificate_packs",
        "verify_cloudflare_token",
    }
    assert all(t.read_only for t in tools) and set(registered) == {t.name for t in tools}
    assert cloudflare.build_tools("  ", _Executor()) == []  # type: ignore[arg-type]


def test_a_refused_envelope_states_its_error() -> None:
    body = {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]}
    assert cloudflare.envelope_error(body, "list the zones") == (
        "Error: Cloudflare refused to list the zones: 10000 Authentication error"
    )
    assert cloudflare.envelope_error({"success": True, "result": []}, "x") is None
    assert cloudflare.envelope_error("nope", "x") is not None


async def test_read_cloudflare_reads_every_zone_settings_and_packs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    answers = {
        "/zones": {"success": True, "result": [ZONE], "result_info": {"page": 1, "total_pages": 1}},
        "/zones/z1/settings": SETTINGS,
        "/zones/z1/ssl/certificate_packs": PACKS,
    }
    monkeypatch.setattr(cloudflare, "safe_request", _router(answers, seen))
    read = await cloudflare_crypto.read_crypto(TOKEN, client=object())
    assert read.error == ""
    assert [p for p, _ in seen] == ["/zones", "/zones/z1/settings", "/zones/z1/ssl/certificate_packs"]
    assert seen[0][1] == {"page": 1, "per_page": cloudflare.ZONE_PAGE}
    assert {c.asset_ref for c in read.components} == {"acme.io"}
    by_kind = {c.kind: c for c in read.components}
    assert by_kind["protocol"].name == "TLS 1.0" and by_kind["protocol"].location == "edge"
    assert by_kind["certificate"].quantum_vulnerable == "yes"
    assert "algorithm" in by_kind


async def test_a_token_without_certificate_read_still_gives_the_tls_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    answers = {
        "/zones": {"success": True, "result": [ZONE], "result_info": {"page": 1, "total_pages": 1}},
        "/zones/z1/settings": SETTINGS,
        "/zones/z1/ssl/certificate_packs": "Error: Cloudflare returned HTTP 403 while trying to list the packs.",
    }
    monkeypatch.setattr(cloudflare, "safe_request", _router(answers, seen))
    read = await cloudflare_crypto.read_crypto(TOKEN, client=object())
    assert read.error == "" and "certificate" not in {c.kind for c in read.components}
    assert "protocol" in {c.kind for c in read.components}


async def test_a_permission_code_on_the_packs_still_gives_the_tls_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    answers = {
        "/zones": {"success": True, "result": [ZONE], "result_info": {"page": 1, "total_pages": 1}},
        "/zones/z1/settings": SETTINGS,
        "/zones/z1/ssl/certificate_packs": {"success": False, "errors": [{"code": 9109, "message": "Unauthorized"}]},
    }
    monkeypatch.setattr(cloudflare, "safe_request", _router(answers, seen))
    read = await cloudflare_crypto.read_crypto(TOKEN, client=object())
    assert read.error == "" and "protocol" in {c.kind for c in read.components}


@pytest.mark.parametrize(
    "failure",
    [
        "Error: Cloudflare transient error (503) persisted after 3 attempts while trying to list the packs.",
        "Error: Cloudflare returned HTTP 429 while trying to list the packs.",
        "Error: Cloudflare returned a non-JSON response while trying to list the packs.",
    ],
)
async def test_a_failed_certificate_read_is_a_partial_read_not_no_certificates(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    # Review on #4007 (P2): a failed packs read must not replace the stored certificates with none.
    seen: list[tuple[str, dict[str, Any]]] = []
    answers = {
        "/zones": {"success": True, "result": [ZONE], "result_info": {"page": 1, "total_pages": 1}},
        "/zones/z1/settings": SETTINGS,
        "/zones/z1/ssl/certificate_packs": failure,
    }
    monkeypatch.setattr(cloudflare, "safe_request", _router(answers, seen))
    read = await cloudflare_crypto.read_crypto(TOKEN, client=object())
    assert read.error == failure


def test_the_cloudflare_read_has_a_switch_in_the_drawer() -> None:
    # Review on #4007 (P2): the pass honours ``cloudflare:sync`` exclusions, so the drawer lists it.
    from app.services.ctem.signals import signal_sources as sources
    from app.services.ctem.signals import source_paths

    row = source_paths.PATH_SOURCES[ctem_crypto_sync.TRIGGER_PATH]
    assert ("cloudflare", ctem_crypto_sync.SOURCE_KIND) in {(s.provider, s.kind) for s in row}
    assert ("cloudflare", "sync") in sources.sync_pairs({"cloudflare"})


async def test_unreadable_settings_stop_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    answers = {
        "/zones": {"success": True, "result": [ZONE], "result_info": {"page": 1, "total_pages": 1}},
        "/zones/z1/settings": {"success": False, "errors": [{"code": 9109, "message": "Unauthorized"}]},
    }
    monkeypatch.setattr(cloudflare, "safe_request", _router(answers, seen))
    read = await cloudflare_crypto.read_crypto(TOKEN, client=object())
    assert read.error.startswith("Error: Cloudflare refused") and read.components == []


async def test_the_zones_are_paged(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    zone2 = {"id": "z2", "name": "shop.example"}
    pages = iter(
        [
            {"success": True, "result": [ZONE], "result_info": {"page": 1, "total_pages": 2}},
            {"success": True, "result": [zone2], "result_info": {"page": 2, "total_pages": 2}},
        ]
    )

    async def _request(_client: Any, _method: str, url: str, *_a: Any, **kw: Any) -> tuple[Any, None]:
        path = url.removeprefix(cloudflare.CLOUDFLARE_API)
        seen.append((path, kw.get("params") or {}))
        if path == "/zones":
            return _Resp(next(pages)), None
        return _Resp(SETTINGS if path.endswith("/settings") else {"success": True, "result": []}), None

    monkeypatch.setattr(cloudflare, "safe_request", _request)
    read = await cloudflare_crypto.read_crypto(TOKEN, client=object())
    assert read.error == ""
    assert [p["page"] for path, p in seen if path == "/zones"] == [1, 2]
    assert {c.asset_ref for c in read.components} == {"acme.io", "shop.example"}


async def test_no_token_reads_nothing() -> None:
    read = await cloudflare_crypto.read_crypto("  ", client=object())
    assert read.error == "Cloudflare: no API token" and read.components == []
