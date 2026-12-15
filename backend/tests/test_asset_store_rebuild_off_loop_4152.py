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
from app.services.inventory import asset_identity as identity
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store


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


class _RecordingSession:
    """Records the Core statements; an ORM ``add`` or a flush fails the test (#4191)."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, int]] = []

    async def execute(self, statement: Any, rows: Any = None) -> None:
        self.statements.append((statement.table.name, len(rows or ())))

    def add(self, _row: Any) -> None:
        raise AssertionError("write_canonical builds no ORM object (#4191)")

    async def flush(self) -> None:
        raise AssertionError("write_canonical needs no flush (#4191)")


def _thing(i: int) -> dict[str, Any]:
    return {
        "canonical_key": f"k{i}",
        "name": f"asset {i}",
        "fields": {},
        "merged_on": [],
        "possible_matches": [],
        "sources": [{"source": "s", "external_id": f"e{i}", "identifiers": {}, "fields": {}, "last_seen": None}],
        "software": [
            {
                "vendor": "Acme",
                "product": "Tool",
                "version": "",
                "cpe": "",
                "purl": "",
                "install_date": "",
                "first_seen": "2026-12-08T08:00:00Z",
                "last_seen": None,
                "sources": ["s"],
            }
        ],
    }


@pytest.mark.asyncio
async def test_the_canonical_rows_are_written_as_chunked_core_inserts() -> None:
    db = _RecordingSession()
    count = store.WRITE_CHUNK * 2 + 5
    held = await store.write_canonical(db, uuid.uuid4(), [_thing(i) for i in range(count)], {}, profile_version=1)  # type: ignore[arg-type]
    assert len(held) == count
    # Three statements per table (two full chunks, then the rest), never one row per statement.
    for table in ("organization_assets", "organization_asset_sources", "organization_asset_software"):
        sizes = [n for name, n in db.statements if name == table]
        assert sizes == [store.WRITE_CHUNK, store.WRITE_CHUNK, 5]


def test_the_insert_rows_carry_every_column_and_keep_known_ids() -> None:
    from app.models.organization_asset import (OrganizationAsset,
                                               OrganizationAssetSoftware,
                                               OrganizationAssetSource)

    org, kept = uuid.uuid4(), uuid.uuid4()
    assets, sources, software, held = store.canonical_insert_rows(
        org, [_thing(0), _thing(1)], {"k1": kept}, profile_version=3
    )
    # A Core INSERT applies no ORM default: every column is given, none left to chance.
    for rows, model in (
        (assets, OrganizationAsset),
        (sources, OrganizationAssetSource),
        (software, OrganizationAssetSoftware),
    ):
        assert {c.name for c in model.__table__.columns} == set(rows[0])
    assert assets[1]["id"] == kept and held[identity.RecordRef("s", "e1")] == kept
    assert software[0]["version"] == "unknown" and software[0]["vendor_key"] == "acme"
    assert software[0]["first_seen_at"] is not None and software[0]["asset_id"] == assets[0]["id"]
    assert {r["profile_version"] for r in assets} == {3}
