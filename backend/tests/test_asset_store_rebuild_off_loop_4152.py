"""The asset store rebuild hands the event loop back (#4152).

On ctem.one the upgrade rebuild of an organization ran its pure work (the identity engine,
the weak-key hints, the software edges) and the build of every row in one turn of the web
worker's loop: the loop watchdog saw 2-5 s stalls and the readiness probe answered 503.
The pure parts now run in a thread, the hints are computed in linear time, and the canonical
rows are flushed in chunks. No DB: the session is a fake that counts its flushes.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import organization_asset_records as records
from app.services import organization_asset_store as store


def _slow_hints(by_value: Any, canon: Any, concerned: Any) -> dict[uuid.UUID, list[dict[str, str]]]:
    """The hint loop as it was before #4152 (a list scan per hint), the reference answer."""
    hints: dict[uuid.UUID, list[dict[str, str]]] = {a: [] for a in concerned}
    for (kind, value), holders in sorted(by_value.items()):
        for here in holders:
            for there in sorted(holders - {here}, key=lambda a: canon.get(a, "")):
                hint = {"kind": kind, "value": value, "with": canon.get(there, "")}
                if hint not in hints[here]:
                    hints[here].append(hint)
    return hints


def _fixture(
    assets: int, shared: int
) -> tuple[dict[tuple[str, str], set[uuid.UUID]], dict[uuid.UUID, str], set[uuid.UUID]]:
    ids = [uuid.UUID(int=i + 1) for i in range(assets)]
    canon = {a: f"key-{i:05d}" for i, a in enumerate(ids)}
    by_value: dict[tuple[str, str], set[uuid.UUID]] = {}
    for i, a in enumerate(ids):
        by_value.setdefault(("ip", f"10.0.0.{i % shared}"), set()).add(a)
        by_value.setdefault(("mac", f"m{i % (shared * 2)}"), set()).add(a)
    concerned = {a for holders in by_value.values() if len(holders) > 1 for a in holders}
    return by_value, canon, concerned


def test_the_hints_are_the_ones_the_list_scan_gave() -> None:
    by_value, canon, concerned = _fixture(300, 7)
    assert records.weak_key_hints(by_value, canon, concerned) == _slow_hints(by_value, canon, concerned)


class _CountingCanon(dict[uuid.UUID, str]):
    """A canonical-key map that counts its reads, so the cost is asserted without a wall clock."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.reads = 0

    def get(self, key: Any, default: Any = None) -> Any:
        self.reads += 1
        return super().get(key, default)


def test_the_hints_of_a_large_organization_read_each_holder_once_per_value() -> None:
    # Deterministic guard (no timing, section 17): the holders of a value are ordered once, one
    # canonical-key read per holder, never one sort of the other holders per holder (quadratic).
    by_value, plain, concerned = _fixture(4000, 40)
    canon = _CountingCanon(plain)
    hints = records.weak_key_hints(by_value, canon, concerned)
    assert sum(len(v) for v in hints.values()) > 0
    assert canon.reads == sum(len(holders) for holders in by_value.values())


class _CountingSession:
    def __init__(self) -> None:
        self.added = 0
        self.flushes: list[int] = []

    def add(self, _row: Any) -> None:
        self.added += 1

    async def flush(self) -> None:
        self.flushes.append(self.added)


def _thing(i: int) -> dict[str, Any]:
    return {
        "canonical_key": f"k{i}",
        "name": f"asset {i}",
        "fields": {},
        "merged_on": [],
        "possible_matches": [],
        "sources": [{"source": "s", "external_id": f"e{i}", "identifiers": {}, "fields": {}, "last_seen": None}],
        "software": [],
    }


@pytest.mark.asyncio
async def test_the_canonical_rows_are_flushed_in_chunks() -> None:
    db = _CountingSession()
    count = store.WRITE_CHUNK * 2 + 5
    held = await store.write_canonical(db, uuid.uuid4(), [_thing(i) for i in range(count)], {}, profile_version=1)  # type: ignore[arg-type]
    assert len(held) == count
    # Two chunk boundaries, then the final flush: never one flush for the whole organization.
    assert len(db.flushes) == 3
    assert db.flushes[-1] == db.added
