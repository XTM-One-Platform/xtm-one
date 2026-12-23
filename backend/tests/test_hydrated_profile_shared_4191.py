"""#4191 slice 3: the hydrated profile is built once per version and state of the asset records.

A background pass or a chat turn read the whole profile with every asset record validated
on each call (2.5 to 2.9 s on ctem.one, on the web event loop). The build is now kept per
saved version, list cap, ``pir_names`` and records fingerprint; any record or group write
changes the fingerprint, so the next read builds again.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.inventory import asset_records as records
from app.services.organization import pirs as organization_pirs
from app.services.organization import profile as oc


def _row(version: int = 3, profile: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), version=version, organization_id=uuid.uuid4(), profile=profile or {})


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"fingerprint": ("1", "1", "t0", "0", None, None), "reads": 0}

    async def _imported(_db: Any, _org: Any) -> bool:
        return True

    async def _fingerprint(_db: Any, _org: Any) -> Any:
        return state["fingerprint"]

    async def _lists(_db: Any, _org: Any, *, cap: Any = None) -> Any:
        state["reads"] += 1
        return [{"name": f"host-{state['reads']}"}], [], False

    async def _overlay(_db: Any, profile: Any) -> Any:
        return profile

    monkeypatch.setattr(oc, "_HYDRATED", {})
    monkeypatch.setattr(records, "is_imported", _imported)
    monkeypatch.setattr(records, "profile_lists", _lists)
    monkeypatch.setattr(oc, "_records_fingerprint", _fingerprint)
    monkeypatch.setattr(organization_pirs, "overlay_profile", _overlay)
    return state


async def test_the_same_version_and_records_are_built_once(store: dict[str, Any]) -> None:
    row = _row()
    first = await oc.hydrated_profile(None, row)  # type: ignore[arg-type]
    second = await oc.hydrated_profile(None, row)  # type: ignore[arg-type]
    assert store["reads"] == 1
    assert [a.name for a in first.assets_exposure] == [a.name for a in second.assets_exposure] == ["host-1"]
    # Each caller gets its own copy: a caller that rebinds a field never changes the held one.
    assert first is not second


async def test_a_records_write_a_new_version_or_whole_builds_again(store: dict[str, Any]) -> None:
    row = _row()
    await oc.hydrated_profile(None, row)  # type: ignore[arg-type]
    store["fingerprint"] = ("1", "2", "t1", "0", None, None)  # a record was written
    again = await oc.hydrated_profile(None, row)  # type: ignore[arg-type]
    assert store["reads"] == 2
    assert [a.name for a in again.assets_exposure] == ["host-2"]
    await oc.hydrated_profile(None, row, whole=True)  # type: ignore[arg-type]
    assert store["reads"] == 3
    newer = SimpleNamespace(id=uuid.uuid4(), version=4, organization_id=row.organization_id, profile={})
    await oc.hydrated_profile(None, newer)  # type: ignore[arg-type]
    assert store["reads"] == 4


async def test_the_pir_names_backfill_in_place_is_read(store: dict[str, Any]) -> None:
    row = _row(profile={"pir_names": {}})
    await oc.hydrated_profile(None, row)  # type: ignore[arg-type]
    row.profile = {"pir_names": {"PIR-1": "Ransomware"}}
    await oc.hydrated_profile(None, row)  # type: ignore[arg-type]
    assert store["reads"] == 2


async def test_no_fingerprint_builds_every_time(store: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unreadable(_db: Any, _org: Any) -> Any:
        return None

    monkeypatch.setattr(oc, "_records_fingerprint", _unreadable)
    row = _row()
    await oc.hydrated_profile(None, row)  # type: ignore[arg-type]
    await oc.hydrated_profile(None, row)  # type: ignore[arg-type]
    assert store["reads"] == 2
    assert oc._HYDRATED == {}


async def test_the_cache_stays_bounded(store: dict[str, Any]) -> None:
    for version in range(10):
        await oc.hydrated_profile(None, _row(version=version))  # type: ignore[arg-type]
    assert len(oc._HYDRATED) <= oc._HYDRATED_MAX


async def test_a_newer_state_of_the_records_replaces_the_held_one(store: dict[str, Any]) -> None:
    """#6299: an earlier state answers no read any more; the capped and the whole list are held apart."""
    row = _row()
    await oc.hydrated_profile(None, row, whole=True)  # type: ignore[arg-type]
    for write in range(4):
        store["fingerprint"] = ("1", str(write), f"t{write}", "0", None, None)
        await oc.hydrated_profile(None, row)  # type: ignore[arg-type]
    assert [key[2] for key in oc._HYDRATED] == [True, False]
    assert [a.name for a in list(oc._HYDRATED.values())[-1].assets_exposure] == ["host-5"]


async def test_the_fingerprint_of_an_unreadable_session_is_none() -> None:
    class _Broken:
        async def execute(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("no database")

    assert await oc._records_fingerprint(_Broken(), uuid.uuid4()) is None  # type: ignore[arg-type]
