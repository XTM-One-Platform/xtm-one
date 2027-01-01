# SPDX-License-Identifier: Apache-2.0

"""#4888: the signal inbox folds OpenCTI ``Software has Vulnerability`` deliveries per (CVE, product family).

An NVD import with software delivers one ``has`` relationship per affected version, each its own
OpenCTI object, so the object fold of #4280 never folded them: the scope gate ran once per version
for one signal. The inbox now keys such a delivery on the signal the listener records it under
(the CVE alone since #6301, ``CVE|family`` before) and records one delivery per
signal and batch, carrying every version. Nothing reads the inventory: a delivery is never dropped
because the product is not installed today (the order-independence constraints of the issue).
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import deliveries as opencti
from app.services.ctem.cases import inbox_drain
from app.services.ctem.signals import signal_inbox as inbox
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signals

CVE = "CVE-2026-488801"


def _has(n: int, source: str, *, cve: str = CVE) -> dict[str, Any]:
    return {
        "type": "create",
        "data": {
            "type": "relationship",
            "relationship_type": "has",
            "id": f"relationship--{n:08d}",
            "target_ref": "vulnerability--0001",
            "extensions": {
                opencti.OPENCTI_EXTENSION: {"id": f"internal-{n}", "source_value": source, "target_value": cve}
            },
        },
    }


def _row(row_id: int, payload: dict[str, Any], created_at: int | None = None) -> tuple[Any, ...]:
    return (row_id, "opencti", "i", "create", payload, True, 0, row_id if created_at is None else created_at)


def _record_fields(payload: dict[str, Any]) -> dict[str, Any]:
    found = listeners.match("opencti", "create", payload)
    assert found is not None
    return found[1]


def test_the_versions_of_one_family_share_the_signal_key() -> None:
    first = inbox.signal_key("opencti", "i", "create", _has(1, "google chrome 4.0.249.14"))
    second = inbox.signal_key("opencti", "i", "create", _has(2, "Google Chrome 107.0.5261.0"))
    assert first is not None and first == second
    assert first.startswith(inbox.SIGNAL_KEY_PREFIX)
    assert first.endswith(f":{CVE}")


def test_five_thousand_versions_record_once_with_fifty_versions_and_the_total() -> None:
    batch = [_row(n, _has(n, f"google chrome {n}.0.{n}.1")) for n in range(5000)]
    kept, folded = inbox.fold_signals(batch)
    assert len(kept) == 1 and len(folded) == 4999
    # No row lost: every row is the kept one or folded into it.
    assert sorted([kept[0][0], *folded]) == list(range(5000))
    fields = _record_fields(kept[0][4])
    versions = fields["evidence"][signals.SOFTWARE_VERSIONS_EVIDENCE]
    assert len(versions) == signals.SOFTWARE_VERSIONS_KEPT
    assert versions[0] == "google chrome 4999.0.4999.1"
    assert fields["evidence"][signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 5000
    # The signal's stored evidence after the sighting counts every delivery, as 5,000 recordings did.
    merged = signals.merge_evidence({}, fields["evidence"])
    assert merged[signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 5000
    assert len(merged[signals.SOFTWARE_VERSIONS_EVIDENCE]) == signals.SOFTWARE_VERSIONS_KEPT


def test_a_folded_sighting_adds_to_the_stored_total() -> None:
    stored = {signals.SOFTWARE_VERSIONS_EVIDENCE: ["google chrome 1"], signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE: 1}
    batch = [_row(n, _has(n, f"google chrome {n + 2}.0.1")) for n in range(100)]
    kept, _folded = inbox.fold_signals(batch)
    fields = _record_fields(kept[0][4])
    merged = signals.merge_evidence(stored, fields["evidence"])
    assert merged[signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 101


def test_two_families_of_one_cve_fold_into_one_signal_naming_both() -> None:
    # #6301: one signal per CVE; the folded deliveries' products join its ``software`` evidence.
    batch = [_row(n, _has(n, f"google chrome {n}.0")) for n in range(10)]
    batch += [_row(100 + n, _has(100 + n, f"microsoft edge {n}.0")) for n in range(10)]
    kept, folded = inbox.fold_signals(batch)
    assert len(kept) == 1 and len(folded) == 19
    evidence = _record_fields(kept[0][4])["evidence"]
    assert set(evidence["software"]) == {"google chrome", "microsoft edge"}
    assert evidence[signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 20


def test_every_folded_product_reaches_the_gate_past_the_versions_kept() -> None:
    # #6301: 120 one-version SKUs then a few Edge builds fold into one signal; the versions stop at
    # SOFTWARE_VERSIONS_KEPT but every family reaches ``software``, the list the scope gate decides on.
    batch = [_row(n, _has(n, f"acme router rx{n:03d} 1.0")) for n in range(120)]
    batch += [_row(1000 + n, _has(1000 + n, f"microsoft edge {n}.0")) for n in range(3)]
    kept, folded = inbox.fold_signals(batch)
    assert len(kept) == 1 and len(folded) == 122
    evidence = _record_fields(kept[0][4])["evidence"]
    assert len(evidence[signals.SOFTWARE_VERSIONS_EVIDENCE]) == signals.SOFTWARE_VERSIONS_KEPT
    assert evidence[signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 123
    families = {listeners.folded_product(f"acme router rx{n:03d} 1.0") for n in range(120)}
    families.add(listeners.folded_product("microsoft edge 0.0"))
    assert set(evidence["software"]) == families
    assert len(evidence["software"]) == 121


def test_folded_skus_that_name_no_version_each_reach_the_gate() -> None:
    # #6301: one Software per hardware SKU names no version: each folded delivery still brings its product.
    batch = [_row(n, _has(n, f"Acme Router RX{n:03d}")) for n in range(127)]
    kept, folded = inbox.fold_signals(batch)
    assert len(kept) == 1 and len(folded) == 126
    evidence = _record_fields(kept[0][4])["evidence"]
    assert {p.casefold() for p in evidence["software"]} == {f"acme router rx{n:03d}" for n in range(127)}
    assert len(evidence["software"]) == 127


def test_folded_products_survive_a_second_fold() -> None:
    # #6301: a row already carrying folded products (an earlier drain) keeps them when folded again.
    first = inbox.with_folded(_has(1, "google chrome 1.0"), [_row(2, _has(2, "microsoft edge 1.0"))])
    again = inbox.with_folded(_has(3, "mozilla firefox 1.0"), [_row(1, first)])
    products = again[listeners.FOLDED_VERSIONS_KEY]["products"]
    assert listeners.folded_product("microsoft edge 1.0") in products
    assert listeners.folded_product("google chrome 1.0") in products


def test_a_placeholder_software_keeps_one_signal_per_cve() -> None:
    batch = [_row(n, _has(n, "n/a n/a (n/a)")) for n in range(5)]
    batch += [_row(10 + n, _has(10 + n, "n/a n/a (n/a)", cve="CVE-2026-488802")) for n in range(5)]
    kept, folded = inbox.fold_signals(batch)
    assert len(kept) == 2 and len(folded) == 8
    keys = {_record_fields(row[4])["dedupe_key"] for row in kept}
    assert len(keys) == 2
    for row in kept:
        assert signals.SOFTWARE_VERSIONS_EVIDENCE not in _record_fields(row[4])["evidence"]


def test_other_deliveries_are_never_signal_folded() -> None:
    vulnerability = {"type": "create", "data": {"type": "vulnerability", "id": "vulnerability--1", "name": CVE}}
    assert inbox.signal_key("opencti", "i", "create", vulnerability) is None
    assert inbox.signal_key("openaev", "i", "create", _has(1, "google chrome 1")) is None
    assert inbox.signal_key("opencti", "i", "delete", _has(1, "google chrome 1")) is None
    named = _has(1, "google chrome 1")
    named[inbox.TRACKED_KEY] = ["org-1"]
    assert inbox.signal_key("opencti", "i", "create", named) is None
    pir = _has(1, "google chrome 1")
    pir["xtm_source"] = "pir_playbook"
    assert inbox.signal_key("opencti", "i", "create", pir) is None


def test_the_signal_fold_reads_no_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Order independence: the fold is pure; no profile or inventory read can drop a delivery."""
    from app.services.ctem.assets import primary_assets as ctem_primary_assets

    def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the inbox fold never reads the inventory")

    for name in ("load_inventory", "reachers_of", "runs_versioned"):
        if hasattr(ctem_primary_assets, name):
            monkeypatch.setattr(ctem_primary_assets, name, _never)
    batch = [_row(n, _has(n, f"google chrome {n}.0.1")) for n in range(20)]
    kept, folded = inbox.fold_signals(batch)
    assert len(kept) == 1 and len(folded) == 19


def test_order_vulnerability_first_then_its_has_links() -> None:
    """Order 1: the CVE recorded first (its own object), then 5,000 ``has`` creates: one recording, all versions."""
    vulnerability = {"type": "create", "data": {"type": "vulnerability", "id": "vulnerability--0001", "name": CVE}}
    batch = [_row(0, vulnerability)] + [_row(n, _has(n, f"google chrome {n}.0.1")) for n in range(1, 5001)]
    kept, folded = inbox.fold_signals(batch)
    assert [row[0] for row in kept] == [0, 5000]
    assert len(folded) == 4999
    fields = _record_fields(kept[1][4])
    assert fields["evidence"][signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 5000


def test_order_links_days_before_the_inventory_keep_the_signal_and_its_versions() -> None:
    """Order 2 and 3: the fold keys on the delivery alone, so the signal is the same whatever the inventory holds.

    The links folded while the product is absent record the ``CVE|family`` signal with its versions; the gate
    decides it again when the product is added (``recheck_parked``), as it would have for each version.
    """
    early = inbox.fold_signals([_row(n, _has(n, f"google chrome {n}.0.1")) for n in range(50)])[0]
    late = inbox.fold_signals([_row(n, _has(n, f"google chrome {n}.0.1")) for n in range(50)])[0]
    unfolded = _record_fields(_has(1, "google chrome 1.0.1"))
    assert _record_fields(early[0][4])["dedupe_key"] == _record_fields(late[0][4])["dedupe_key"]
    assert _record_fields(early[0][4])["dedupe_key"] == unfolded["dedupe_key"]


async def test_accept_stores_the_signal_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    added: list[Any] = []

    class _Db:
        async def __aenter__(self) -> _Db:
            return self

        async def __aexit__(self, *_e: Any) -> bool:
            return False

        def add(self, row: Any) -> None:
            added.append(row)

        async def commit(self) -> None:
            return None

    monkeypatch.setattr(database, "async_session", lambda: _Db())
    await inbox.accept("opencti", "i", "create", _has(1, "google chrome 1.0.1"), verified=True)
    await inbox.accept("opencti", "i", "create", _has(2, "google chrome 2.0.1"), verified=True)
    assert added[0].object_key == added[1].object_key
    assert added[0].object_key.startswith(inbox.SIGNAL_KEY_PREFIX)


async def test_the_drain_records_one_signal_per_batch_and_counts_the_folds(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    rows = [
        SimpleNamespace(
            id=n,
            provider="opencti",
            integration_id="i",
            event_key="create",
            payload=_has(n, f"google chrome {n}.0" if n < 300 else f"microsoft edge {n}.0"),
            verified=True,
            attempts=0,
            created_at=n,
        )
        for n in range(400)
    ]
    recorded: list[dict[str, Any]] = []
    deleted: list[Any] = []

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_e: Any) -> bool:
            return False

        async def commit(self) -> None:
            return None

    async def claim(_db: Any, limit: int, **_k: Any) -> list[Any]:
        return rows[:limit]

    async def record(_p: str, _i: str, _e: str, payload: dict[str, Any], **_k: Any) -> bool:
        recorded.append(payload)
        return True

    async def delete_many(row_ids: list[Any]) -> None:
        deleted.extend(row_ids)

    async def nothing(_batch: Any, **_k: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    # The claim is sized with the process-wide mean recording time, which earlier tests on this worker move.
    monkeypatch.setattr(inbox, "_record_seconds", inbox.INITIAL_RECORD_SECONDS)
    monkeypatch.setattr(inbox, "claim", claim)
    monkeypatch.setattr(inbox_drain, "record", record)
    monkeypatch.setattr(inbox, "_delete_many", delete_many)
    monkeypatch.setattr(inbox, "_superseded", nothing)
    monkeypatch.setattr(inbox, "_fold_into_later", nothing)
    monkeypatch.setattr(inbox, "settles_as_noop", lambda *_a, **_k: False)
    counts = await inbox_drain.drain(400, deadline=time.monotonic() + 60.0)
    # #6301: one CVE, one signal: the 400 deliveries of two products record once.
    assert counts["recorded"] == 1 and counts["coalesced"] == 399
    assert sorted(deleted) == list(range(400))
    totals = sorted(_record_fields(p)["evidence"][signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] for p in recorded)
    assert totals == [400]


class _Later:
    """The latest live delivery of each signal the batch names, as the inbox table would answer it."""

    def __init__(self, rows: list[Any], fail: bool = False) -> None:
        self.rows = rows
        self.fail = fail
        self.committed = False
        self.statements: list[Any] = []

    async def __aenter__(self) -> _Later:
        return self

    async def __aexit__(self, *_e: Any) -> bool:
        return False

    async def execute(self, statement: Any) -> Any:
        if self.fail:
            raise ConnectionError("database down")
        self.statements.append(statement)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.rows))

    async def commit(self) -> None:
        self.committed = True


async def test_a_signal_with_a_later_delivery_waiting_gives_it_its_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    mine = _row(1, _has(1, "google chrome 1.0"), created_at=10)
    key = inbox.signal_key("opencti", "i", "create", mine[4])
    later = SimpleNamespace(id=99, object_key=key, created_at=50, payload=_has(99, "google chrome 9.0"))
    session = _Later([later])
    monkeypatch.setattr(database, "async_session", lambda: session)
    assert await inbox._fold_into_later([mine]) == {1}
    assert session.committed
    from sqlalchemy.dialects import postgresql

    sql = str(session.statements[0].compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "FOR UPDATE" in sql and "SKIP LOCKED" in sql
    fields = _record_fields(later.payload)
    assert fields["evidence"][signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 2
    assert "google chrome 1.0" in fields["evidence"][signals.SOFTWARE_VERSIONS_EVIDENCE]


async def test_no_later_delivery_or_a_failed_read_folds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    mine = _row(1, _has(1, "google chrome 1.0"), created_at=10)
    monkeypatch.setattr(database, "async_session", lambda: _Later([]))
    assert await inbox._fold_into_later([mine]) == set()
    monkeypatch.setattr(database, "async_session", lambda: _Later([], fail=True))
    assert await inbox._fold_into_later([mine]) == set()
    # The row is itself the latest: nothing to fold into.
    key = inbox.signal_key("opencti", "i", "create", mine[4])
    itself = SimpleNamespace(id=1, object_key=key, created_at=10, payload=mine[4])
    monkeypatch.setattr(database, "async_session", lambda: _Later([itself]))
    assert await inbox._fold_into_later([mine]) == set()


async def test_a_batch_with_no_software_delivery_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    def _never() -> Any:
        raise AssertionError("no read for a batch with no software signal")

    monkeypatch.setattr(database, "async_session", _never)
    assert await inbox._fold_into_later([(1, "openaev", "i", "update", {}, True, 0, 1)]) == set()
