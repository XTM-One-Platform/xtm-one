# SPDX-License-Identifier: Apache-2.0

"""One copy of the inventory per process, whatever the number of readers (#6299).

On ctem.one (22 Dec 2026) the heap census of the worker counted exact multiples of one inventory: 5, 6
and 10 primary asset indexes and 8 or 9 copies of the 10,684 software entries per process, all built from
the same rows. The working set sat at 85% of the container for hours. Now an unchanged index, reacher or
software entry is the same object for every reader, and goes when the last reader lets it go.

No DB / network: the session is a fake answering ``load_index``'s statements.
"""

from __future__ import annotations

import gc
import tracemalloc
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as org_context

ORG = uuid.UUID("00000000-0000-4000-8000-000000006299")
OTHER_ORG = uuid.UUID("00000000-0000-4000-8000-000000006300")


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _Session:
    """A fleet of *assets* devices running *products* products each; *changed* devices run another version."""

    def __init__(self, assets: int = 20, products: int = 5, changed: int = 0) -> None:
        self.assets, self.products, self.changed = assets, products, changed

    async def execute(self, statement: Any) -> _Result:
        compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
        sql, params = str(compiled), dict(compiled.params)
        ids = [uuid.UUID(int=i + 1) for i in range(self.assets)]
        if "organization_primary_asset_links" in sql:
            return _Result([(i, None, "billing", "manual", [], "") for i in ids])
        if "named_asset_ids" in params:  # #6614: the names of every record of the merged assets
            return _Result([])
        if "organization_asset_records" in sql:
            return _Result(
                [(i, i, f"host-{i.int}", f"x-{i.int}", {"hostname": f"host-{i.int}"}, "server") for i in ids]
            )
        if "FROM organization_asset_software" in sql:
            return _Result(
                [
                    (i, f"p{n}", f"Product {n}", f"{'2' if i.int <= self.changed else '1'}.{n}.{i.int}")
                    for i in params["asset_ids"]
                    for n in range(self.products)
                ]
            )
        return _Result([])


@pytest.fixture(autouse=True)
def _lane(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.core import cpu_lanes

    async def inline(work: Any, *, lane: str = "gate") -> Any:
        return work()

    monkeypatch.setattr(cpu_lanes, "run_in_cpu_lane", inline)


async def _load(organization_id: uuid.UUID = ORG, **fleet: int) -> pa.PrimaryAssetIndex:
    return await pa.load_index(_Session(**fleet), organization_id)  # type: ignore[arg-type]


async def test_two_reads_of_an_unchanged_fleet_are_one_index() -> None:
    first = await _load()
    assert first.reach(["Product 1"]), "the index reaches its primary asset"
    second = await _load()
    assert second is first
    assert second._cache, "the matching done by the first reader serves the second"


async def test_a_changed_device_costs_that_device_alone() -> None:
    before = await _load()
    after = await _load(changed=1)
    assert after is not before
    assert after.fingerprint() != before.fingerprint()
    held = {id(r) for r in before.reachers}
    assert [r.name for r in after.reachers if id(r) not in held] == ["host-1"]
    changed = next(r for r in after.reachers if r.name == "host-1")
    assert changed.versions["Product 1"] == {"2.1.1"}


async def test_two_organizations_never_share_an_index() -> None:
    mine, theirs = await _load(), await _load(OTHER_ORG)
    assert mine is not theirs
    assert not {id(r) for r in mine.reachers} & {id(r) for r in theirs.reachers}


async def test_an_index_nobody_holds_is_released() -> None:
    index = await _load(assets=7)
    key = (ORG, index.fingerprint())
    assert key in pa._SHARED_INDEXES
    del index
    gc.collect()
    assert key not in pa._SHARED_INDEXES
    assert not [k for k in pa._SHARED_REACHERS if k[0] == ORG]


async def test_ten_readers_hold_the_memory_of_one() -> None:
    """The soak: ten generations kept alive, one device changing in each, grow by a fraction of one index."""
    gc.collect()
    tracemalloc.start()
    try:
        held = [await _load(assets=200, products=40)]
        gc.collect()
        one = tracemalloc.get_traced_memory()[0]
        for generation in range(1, 10):
            held.append(await _load(assets=200, products=40, changed=generation))
        gc.collect()
        ten = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert len({id(index) for index in held}) == 10
    assert ten < 2 * one, f"ten generations hold {ten} bytes, one holds {one}"


def test_the_index_caches_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "INDEX_CACHE_MAX", 3)
    link = pa.Link("billing", "manual")
    reacher = pa.Reacher(name="host", products={"p": "Product"}, links=[(link, "asset", "host")])
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])
    for n in range(10):
        index._running(f"Reference {n}")
    assert len(index._cache) <= 3
    assert len(index._label_cache) <= 3
    assert index._running("Product") == frozenset({0})


def _software(version: str = "1.0") -> list[dict[str, Any]]:
    return [{"product": "Example Server", "vendor": "Example", "cpe": "", "version": version}]


def test_the_software_entries_are_shared_and_released(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.inventory import software_store

    monkeypatch.setattr(software_store, "matcher_entries", lambda software: software)
    first = org_context._software_entries(_software())
    second = org_context._software_entries(_software())
    newer = org_context._software_entries(_software("2.0"))
    assert first[0] is second[0]
    assert (first[0].version, newer[0].version, first[0].source) == ("1.0", "2.0", "software")
    key = ("Example Server", "Example", "", "1.0")
    assert key in org_context._SHARED_SOFTWARE
    del first, second
    gc.collect()
    assert key not in org_context._SHARED_SOFTWARE


def test_the_key_index_holds_the_asset_list_never_the_profile() -> None:
    assets = [org_context.AssetEntry(name="host-1")]
    base = org_context.OrganizationProfile(name="Example").model_copy(update={"assets_exposure": assets})
    first = gate.profile_keys(base)
    copies = [base.model_copy(update={"software": []}) for _ in range(10)]
    assert all(gate.profile_keys(copy) is first for copy in copies), "one index for the copies of one asset list"
    held = [entry[0] for entry in gate._PROFILE_KEYS.values()]
    assert any(entry is assets for entry in held)
    assert not any(isinstance(entry, org_context.OrganizationProfile) for entry in held)


def _rows(count: int, *, seen: int = 0) -> list[dict[str, Any]]:
    """*count* device rows as the records answer them; the first *seen* were seen again by a sync."""
    return [
        {
            "name": f"host-{n}",
            "category": "host",
            "source": "intune",
            "external_id": f"device-{n}",
            "hostname": f"host-{n}.example.com",
            "serial": f"SN{n:08d}",
            "device_id": f"00000000-0000-4000-8000-{n:012d}",
            "mac": [f"02:00:00:{n // 65536:02x}:{n // 256 % 256:02x}:{n % 256:02x}"],
            "ip": [f"10.{n // 65536}.{n // 256 % 256}.{n % 256}"],
            "products": ["Example Server", "Example Agent"],
            "tags": ["managed"],
            "last_seen": "2026-12-23T05:00:00Z" if n < seen else "2026-12-22T05:00:00Z",
        }
        for n in range(count)
    ]


def _profile(rows: list[dict[str, Any]]) -> org_context.OrganizationProfile:
    assets = [org_context.shared_asset_entry(row) for row in rows]
    return org_context.OrganizationProfile(name="Example").model_copy(update={"assets_exposure": assets})


def test_a_record_write_costs_the_written_asset_alone() -> None:
    before, after = _profile(_rows(20)), _profile(_rows(20, seen=1))
    pairs = list(zip(before.assets_exposure, after.assets_exposure, strict=True))
    assert [old.name for old, new in pairs if old is not new] == ["host-0"]
    assert after.assets_exposure[0].last_seen == "2026-12-23T05:00:00Z"
    assert before.assets_exposure[0].last_seen == "2026-12-22T05:00:00Z"


def test_an_asset_without_an_external_id_is_never_shared() -> None:
    """A save writes the id it gives such a row back on its entry: another profile must not see it."""
    first, second = (org_context.shared_asset_entry({"name": "typed", "external_id": ""}) for _ in range(2))
    first.external_id = "given-by-the-save"
    assert second.external_id == ""


def test_an_asset_entry_nobody_holds_is_released() -> None:
    gc.collect()
    before = len(org_context._SHARED_ASSETS)
    entry = org_context.shared_asset_entry({"name": "released", "external_id": "released-6299"})
    assert len(org_context._SHARED_ASSETS) == before + 1
    del entry
    gc.collect()
    assert len(org_context._SHARED_ASSETS) == before


def test_the_key_index_is_shared_until_a_key_changes() -> None:
    first = gate.profile_keys(_profile(_rows(20)))
    assert gate.profile_keys(_profile(_rows(20, seen=20))) is first, "a sync that only moved last_seen"
    renamed = _rows(20)
    renamed[3]["hostname"] = "renamed.example.com"
    other = gate.profile_keys(_profile(renamed))
    assert other is not first
    assert other.assets_named({"renamed.example.com"}, set()) == [3]
    assert gate.profile_keys(_profile(list(reversed(_rows(20))))) is not first, "an index answers positions"


def test_the_key_index_digest_names_every_field_the_index_reads() -> None:
    read: set[str] = set()
    entry = org_context.shared_asset_entry(_rows(1)[0])

    class _Spy:
        def __getattr__(self, name: str) -> Any:
            read.add(name)
            return getattr(entry, name)

    gate._build_profile_keys([_Spy()])  # type: ignore[list-item]
    assert read == set(gate.PROFILE_KEY_FIELDS)


def test_an_asset_list_unused_for_long_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(gate, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(gate, "_PROFILE_KEYS", type(gate._PROFILE_KEYS)())
    old, current = _profile(_rows(3)), _profile(_rows(3, seen=1))
    gate.profile_keys(old)
    clock[0] += gate.PROFILE_KEYS_SECONDS - 1
    gate.profile_keys(current)
    assert len(gate._PROFILE_KEYS) == 2
    clock[0] += 1
    gate.profile_keys(current)
    assert [entry[0] for entry in gate._PROFILE_KEYS.values()] == [current.assets_exposure]


def test_a_sync_of_many_writes_holds_the_memory_of_two_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    """The soak: a sync that sees every device again in 36 steps, every state of the list still held by a reader."""
    monkeypatch.setattr(gate, "_PROFILE_KEYS", type(gate._PROFILE_KEYS)())
    count, steps = 720, 36
    gc.collect()
    tracemalloc.start()
    try:
        held = [_profile(_rows(count))]
        indexes = [gate.profile_keys(held[0])]
        gc.collect()
        one = tracemalloc.get_traced_memory()[0]
        for step in range(1, steps + 1):
            held.append(_profile(_rows(count, seen=step * count // steps)))
            indexes.append(gate.profile_keys(held[-1]))
        gc.collect()
        every = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert len({id(asset) for profile in held for asset in profile.assets_exposure}) == 2 * count
    assert len({id(index) for index in indexes}) == 1
    assert every < 3 * one, f"{steps + 1} lists hold {every} bytes, one holds {one}"
