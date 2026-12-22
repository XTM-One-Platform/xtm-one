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
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services import ctem_primary_assets as pa
from app.services import ctem_scope_gate as gate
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
    from app.services import ctem_scope_gate_store

    async def inline(work: Any, *, lane: str = "gate") -> Any:
        return work()

    monkeypatch.setattr(ctem_scope_gate_store, "run_in_cpu_lane", inline)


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
