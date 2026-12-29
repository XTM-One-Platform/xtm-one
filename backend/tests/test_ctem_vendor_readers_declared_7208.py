# SPDX-License-Identifier: Apache-2.0
"""The attack-surface readers and the code hosts are declared by their provider packages (#7208).

Today's readers and their order are pinned, then an invented provider with the same declaration is read by the
shared modules with no change in them.
"""

from __future__ import annotations

import sys
import uuid
from importlib import import_module
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest

from app.integrations import signal_sources
from app.services import integration_tools
from app.services.ctem.scoping import surface_source
from app.services.ctem.signals.signal_sources import CODE_HOSTS, SURFACE_READERS, attack_surface_providers
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import code_findings_sync as ctem_code_findings_sync
from app.services.ctem.surface import attack_surface as surface
from app.services.inventory.connectors import code

INVENTED = "acme_forge"


@pytest.fixture
def declared(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """An invented provider whose one module is both its surface reader and its code host."""
    assert SURFACE_READERS  # every provider package is imported before the table is copied
    monkeypatch.setattr(signal_sources, "_PROVIDERS", dict(signal_sources.signal_sources()))
    module = ModuleType("acme_forge_reader")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    signal_sources.register_signal_sources(INVENTED, order=135, surface_read=module.__name__, code_host=module.__name__)
    return module


def test_the_attack_surface_readers_and_their_order() -> None:
    assert list(surface_source.SUPPORTED_PROVIDERS) == ["shodan", "censys", "gti"]
    assert set(SURFACE_READERS) == set(attack_surface_providers())
    assert {p: import_module(m).READER.provider for p, m in SURFACE_READERS.items()} == {p: p for p in SURFACE_READERS}


def test_the_code_hosts_and_their_order() -> None:
    assert list(ctem_code_findings_sync.PROVIDERS) == ["github", "gitlab"] == list(code.SOURCES)
    assert all({s.provider for s in code.code_host(p).specs} == {p} for p in CODE_HOSTS)
    assert all(code.code_host(p).owners_filter == code.FILTERS[p][0] for p in CODE_HOSTS)


async def test_a_declared_reader_is_built_with_the_credential_of_the_owner(
    declared: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    declared.READER = lambda credential: ("reader", credential)  # type: ignore[attr-defined]

    async def _token(*_a: Any, **_kw: Any) -> str:
        return " key "

    async def _get(_model: Any, _id: uuid.UUID) -> Any:
        return SimpleNamespace(provider=INVENTED, user_id=None)

    monkeypatch.setattr(integration_tools, "_get_token", _token)
    db = cast(Any, SimpleNamespace(get=_get))
    reader: Any = await surface._reader_of(db, str(uuid.uuid4()))
    assert reader == ("reader", "key")
    assert list(surface_source.SUPPORTED_PROVIDERS) == ["shodan", INVENTED, "censys", "gti"]


async def test_a_declared_code_host_is_read_with_its_own_functions(declared: ModuleType) -> None:
    spec = ctem_code_findings.FindingSpec(INVENTED, "code_flaw", "inside", "code", lambda _f: None)

    async def _list(*_a: Any) -> tuple[list[dict[str, Any]], bool, str]:
        return [{"id": "1"}, {"id": "2", "archived": True}, {"id": ""}], False, ""

    async def _findings(_client: Any, _api: str, headers: dict[str, str], row: dict[str, Any], result: Any) -> None:
        result.findings[row["external_id"]] = [headers]

    declared.HOST = SimpleNamespace(  # type: ignore[attr-defined]
        headers=lambda token: {"token": token},
        host_of=lambda api: api,
        list_repositories=_list,
        row=lambda repo, *, host: {"external_id": repo["id"], "host": host},
        findings=_findings,
        specs=(spec,),
    )
    read = await code.read_code_findings(INVENTED, "t", "https://forge.example", client=object())
    assert (read.error, read.repositories, read.findings) == ("", 1, {"1": [{"token": "t"}]})
    assert ctem_code_findings.specs_of(INVENTED) == (spec,)
    assert INVENTED in ctem_code_findings_sync.PROVIDERS
