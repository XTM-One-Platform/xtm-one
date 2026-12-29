"""The primary asset index of a view build is served from the worker's last read (#4152).

On ctem.one (build 31af6da, 1,941 members) the index read was the slowest step of a warm
case view, 2.4 to 3.1 s. The index of an organization now answers the next view builds for
60 s, then up to 240 s more while one background read per organization replaces it; an
index that could not be read is never held.

No DB / network: the index read is a fake, the clock is patched.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import identifier_index
from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import own_session

ORG = uuid.uuid4()


def _wire(monkeypatch: pytest.MonkeyPatch, reads: list[int], *, loaded: bool = True) -> list[float]:
    clock = [1000.0]

    async def read(organization_id: Any) -> tuple[Any, dict[str, str]]:
        assert organization_id == ORG
        reads.append(len(reads) + 1)
        return SimpleNamespace(loaded=loaded, reachers=[len(reads)]), {"payments": f"Payments {len(reads)}"}

    monkeypatch.setattr(source, "_read_primary_asset_reach_apart", read)
    monkeypatch.setattr(source.time, "monotonic", lambda: clock[0])
    return clock


async def test_a_fresh_index_answers_without_a_read(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []
    clock = _wire(monkeypatch, reads)

    first = await source._primary_asset_reach_apart(ORG)
    clock[0] += 30
    second = await source._primary_asset_reach_apart(ORG)

    assert reads == [1]
    assert second is first


async def test_a_stale_index_answers_while_one_background_read_replaces_it(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []
    clock = _wire(monkeypatch, reads)

    first = await source._primary_asset_reach_apart(ORG)
    clock[0] += identifier_index.REACH_MEMO_SECONDS + 10
    served = await source._primary_asset_reach_apart(ORG)
    again = await source._primary_asset_reach_apart(ORG)

    assert served is first and again is first, "the held index answers while it is read again"
    assert len(source._REACH_REFRESHES) == 1, "one background read per organization"
    await asyncio.gather(*source._REACH_REFRESHES.values())

    replaced = await source._primary_asset_reach_apart(ORG)
    assert reads == [1, 2]
    assert replaced[1] == {"payments": "Payments 2"}


async def test_an_expired_index_is_read_on_the_request_path(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []
    clock = _wire(monkeypatch, reads)

    await source._primary_asset_reach_apart(ORG)
    clock[0] += identifier_index.REACH_MEMO_SECONDS + identifier_index.REACH_STALE_SECONDS + 1
    out = await source._primary_asset_reach_apart(ORG)

    assert reads == [1, 2]
    assert out[1] == {"payments": "Payments 2"}
    assert not source._REACH_REFRESHES


async def test_an_unread_index_is_never_held(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []
    _wire(monkeypatch, reads, loaded=False)

    await source._primary_asset_reach_apart(ORG)
    await source._primary_asset_reach_apart(ORG)

    assert reads == [1, 2]
    assert str(ORG) not in source._reach_memo


class _Session:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: Any) -> None:
        return None


async def test_the_index_is_warmed_at_boot_so_the_first_view_finds_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4671: the first case view of each pod read the index cold, 2.7 to 4.0 s on ctem.one."""
    reads: list[int] = []
    clock = _wire(monkeypatch, reads)

    async def primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    from app.services import organizations

    monkeypatch.setattr(organizations, "get_primary", primary)
    monkeypatch.setattr(own_session, "open_session", _Session)

    assert await source.warm_primary_asset_reach() is True
    clock[0] += 5
    await source._primary_asset_reach_apart(ORG)
    assert reads == [1], "the view answers from the index the boot read"


async def test_without_a_primary_organization_nothing_is_warmed(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []
    _wire(monkeypatch, reads)

    async def no_primary(_db: Any) -> Any:
        return None

    from app.services import organizations

    monkeypatch.setattr(organizations, "get_primary", no_primary)
    monkeypatch.setattr(own_session, "open_session", _Session)
    assert await source.warm_primary_asset_reach() is False
    assert reads == []


def test_the_keep_warm_spacing_is_inside_the_window_an_index_is_served() -> None:
    """#4671: a held index is read again before it expires, so a quiet pod never serves it cold."""
    assert source.REACH_KEEP_WARM_SECONDS < identifier_index.REACH_MEMO_SECONDS + identifier_index.REACH_STALE_SECONDS


def test_the_held_index_skips_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "_settled_indexes", {})
    calls: list[int] = []

    class Index:
        def fingerprint(self) -> str:
            calls.append(1)
            return "same"

    index = Index()
    assert source._settled_index(ORG, index) is index
    assert source._settled_index(ORG, index) is index
    assert calls == [1], "the index matched last is answered without a second digest"
