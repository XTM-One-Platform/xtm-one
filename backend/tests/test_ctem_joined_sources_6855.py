# SPDX-License-Identifier: Apache-2.0

"""#6855: a signal several providers saw counts for each of them on the Sources table and on the Overview."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import ctem_signals as route
from app.services.ctem.signals import signal_refused as refused
from app.services.ctem.signals import signals
from app.services.ctem.sources import added_sources as added

OLD = "2026-12-20T06:00:00+00:00"
NEW = "2026-12-27T06:00:00+00:00"


def _seen(number: int, last: str | None = OLD) -> dict[str, Any]:
    return {"signals_30d": number, "agents_30d": 0, "last_signal_at": last}


def test_a_joined_signal_counts_on_each_of_its_providers() -> None:
    activity = {("a+b", ""): _seen(10, NEW), ("a", ""): _seen(5), ("b", ""): _seen(2)}
    rows = signals.attribute_signals([("a", "1"), ("b", "2")], activity)
    assert rows == {("a", "1"): _seen(15, NEW), ("b", "2"): _seen(12, NEW)}


def test_a_provider_not_added_gains_no_row() -> None:
    rows = signals.attribute_signals([("a", "1")], {("a+b", ""): _seen(10), ("b", ""): _seen(2)})
    assert rows == {("a", "1"): _seen(10)}


def test_a_joined_signal_naming_the_integration_of_one_provider() -> None:
    sources = [("a", "1"), ("a", "2"), ("b", "3")]
    rows = signals.attribute_signals(sources, {("a+b", "2"): _seen(4)})
    assert [rows[s]["signals_30d"] for s in sources] == [0, 4, 4]


def test_a_provider_with_two_integrations_is_never_guessed() -> None:
    sources = [("a", "1"), ("b", "2"), ("b", "3")]
    rows = signals.attribute_signals(sources, {("a+b", ""): _seen(4)})
    assert [rows[s]["signals_30d"] for s in sources] == [4, 0, 0]


@pytest.mark.parametrize(
    "stored", ["microsoft_defender_tvm", "microsoft_defender_tvm+shodan", "mde+defender", "defender+defender"]
)
def test_an_older_spelling_counts_once_on_its_integration(stored: str) -> None:
    rows = signals.attribute_signals([("defender", "1")], {(stored, ""): _seen(3)})
    assert rows == {("defender", "1"): _seen(3)}


def test_a_signal_several_integrations_delivered_counts_on_each() -> None:
    sources = [("a", "1"), ("a", "2"), ("a", "3")]
    rows = signals.attribute_signals(sources, {("a", "1,2"): _seen(6), ("a", "2,gone"): _seen(1)})
    assert [rows[s]["signals_30d"] for s in sources] == [6, 7, 0]
    # Neither integration is added any more: the provider's one source takes it, once.
    assert signals.attribute_signals([("a", "9")], {("a", "1,2"): _seen(6)}) == {("a", "9"): _seen(6)}


async def test_the_integrations_of_a_signal_are_read_from_their_list() -> None:
    at = datetime(2026, 12, 27, 6, tzinfo=UTC)

    class _Db:
        async def execute(self, _stmt: Any) -> Any:
            listed = [("a", '["i-1", "i-2"]', "p", 3, at, 0), ("a", "i-1", "p", 2, at, 0), ("b", "[odd", "p", 1, at, 0)]
            return SimpleNamespace(all=lambda: listed)

    out = await signals.activity_by_path(
        cast(AsyncSession, _Db()), organization_id=uuid.UUID(int=1), recorded_by=None, since=at
    )
    assert {key: value["signals_30d"] for key, value in out["p"].items()} == {
        ("a", "i-1,i-2"): 3,
        ("a", "i-1"): 2,
        ("b", "[odd"): 1,
    }


def test_every_added_provider_reads_as_its_own_key() -> None:
    providers = [p["provider"] for p in added.catalog()] + [added.WEBHOOK_PROVIDER]
    assert {p: signals.stored_provider_keys(p) for p in providers} == {p: [p] for p in providers}


@pytest.mark.parametrize(
    ("stored", "seen", "expected"),
    [
        ("shodan", "censys", "shodan+censys"),
        ("shodan+censys", "censys", "shodan+censys"),
        ("shodan", "shodan", "shodan"),
        # A placeholder names no source: the provider that saw it takes its place.
        ("attack_surface", "shodan", "shodan"),
        ("attack_surface", "attack_surface", "attack_surface"),
        # Over the 40 characters of the column the provider is left out whole, never cut.
        ("securityscorecard+shodan+censys", "crowdstrike+gti", "securityscorecard+shodan+censys+gti"),
    ],
)
def test_a_later_provider_joins_the_stored_source(stored: str, seen: str, expected: str) -> None:
    assert signals.joined_source(stored, seen) == expected


def test_a_sighting_kept_while_intake_is_paused_still_joins_its_source() -> None:
    raw = {"trigger_path": "new_exposure", "source_provider": "shodan", "subject_kind": "asset", "subject_ref": "h"}
    assert refused._input({**raw, "joins_sources": True}).joins_sources is True
    assert refused._input(raw).joins_sources is False
    given = signals.SignalInput("new_exposure", "shodan", "asset", "h", joins_sources=True)
    assert signals.normalize(given).joins_sources is True


async def test_the_counts_route_names_the_providers_of_each_source(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _org(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.UUID(int=1))

    async def _reader(_db: Any, _user: Any) -> str | None:
        return None

    async def _count(_db: Any, **_kwargs: Any) -> tuple[int, list[dict[str, Any]]]:
        return 14, [{"source": "shodan+censys", "count": 10}, {"source": "microsoft_defender_tvm", "count": 4}]

    monkeypatch.setattr(route, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(route, "get_primary", _org)
    monkeypatch.setattr(route, "_reader", _reader)
    monkeypatch.setattr(route.signals, "count_signals", _count)
    answer = await route.count_ctem_signals(group_by=["source"], recorded_since=None, db=None, user=None)  # type: ignore[arg-type]
    assert answer["total"] == 14
    assert answer["rows"] == [
        {"source": "shodan+censys", "count": 10, "providers": ["shodan", "censys"]},
        {"source": "microsoft_defender_tvm", "count": 4, "providers": ["defender"]},
    ]
