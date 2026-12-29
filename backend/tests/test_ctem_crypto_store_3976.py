# SPDX-License-Identifier: Apache-2.0

"""The cryptographic inventories stored per asset, their drift signal and the Tenable reader (#3976, slice 3b).

Recorded fixtures only: no live tenant, no database (a fake session holds the stored rows).
"""

from __future__ import annotations

import dataclasses
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import Delete

from app.integrations.providers.tenable import findings as tenable_findings
from app.integrations.providers.tenable.crypto import TENABLE_CERTIFICATE
from app.services.ctem.cases import signal_record
from app.services.ctem.sources import scanner_findings
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings
from app.services.ctem.surface import crypto_inventory as inventory
from app.services.ctem.surface import crypto_store as ctem_crypto_store

ORG = uuid.uuid4()
HOST = "pay.acme.io"


def _rsa(name: str = "RSA", size: int = 2048, ref: str = HOST, source: str = "tenable") -> Any:
    return inventory.component(source, ref, inventory.CERTIFICATE, name, key_size=size, certificate=ref)


def _mlkem(ref: str = HOST) -> Any:
    return inventory.component("tenable", ref, inventory.ALGORITHM, "ML-KEM-768")


def test_components_group_by_asset_without_repeats() -> None:
    grouped = ctem_crypto_store.by_asset([_rsa(), _rsa(), None, _rsa(ref="db.acme.io")])
    assert set(grouped) == {HOST, "db.acme.io"}
    assert len(grouped[HOST]) == 1


def test_a_first_read_is_a_baseline_and_raises_no_drift() -> None:
    current = ctem_crypto_store.by_asset([_rsa()])
    assert ctem_crypto_store.drifts({}, current, lambda _ref: True) == {}


def test_a_new_vulnerable_component_on_a_critical_asset_is_a_drift() -> None:
    old = _mlkem()
    current = ctem_crypto_store.by_asset([old, _rsa()])
    found = ctem_crypto_store.drifts({HOST: [old.key]}, current, lambda _ref: True)
    assert [c.name for c in found[HOST]] == ["RSA"]


def test_no_drift_on_a_non_critical_asset_or_a_known_component() -> None:
    rsa = _rsa()
    current = ctem_crypto_store.by_asset([rsa])
    assert ctem_crypto_store.drifts({HOST: []}, current, lambda _ref: False) == {}
    assert ctem_crypto_store.drifts({HOST: [rsa.key]}, current, lambda _ref: True) == {}


def test_a_quantum_safe_newcomer_is_no_drift() -> None:
    current = ctem_crypto_store.by_asset([_mlkem()])
    assert ctem_crypto_store.drifts({HOST: []}, current, lambda _ref: True) == {}


def test_the_drift_key_is_one_per_source_and_asset() -> None:
    assert ctem_crypto_store.drift_key("tenable", HOST) == f"new_exposure:tenable:{HOST}:cbom_drift"


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.added: list[Any] = []
        self.deletes: list[str] = []

    async def execute(self, stmt: Any) -> Any:
        if isinstance(stmt, Delete):
            self.deletes.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
            return SimpleNamespace(rowcount=1)
        return _Result(self.rows)

    def add(self, row: Any) -> None:
        self.added.append(row)


async def test_store_replaces_the_inventory_and_records_one_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    old = _mlkem()
    stored = SimpleNamespace(asset_ref=HOST, components=[old.as_dict()], read_at=None)
    db = _Db([stored])
    recorded: list[Any] = []

    async def _record(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw["signal"])
        return SimpleNamespace(), True

    monkeypatch.setattr(signal_record, "record_signal", _record)
    counts = await ctem_crypto_store.store_inventory(
        cast(AsyncSession, db), ORG, "tenable", [old, _rsa(), _rsa(ref="new.acme.io")], critical=lambda _ref: True
    )
    assert counts == {"assets": 2, "components": 3, "drifts": 1, "cleared": 1}
    (clear,) = db.deletes
    assert "NOT IN" in clear and HOST in clear and "new.acme.io" in clear and "'tenable'" in clear
    assert {c["name"] for c in stored.components} == {"ML-KEM-768", "RSA"}
    assert [r.asset_ref for r in db.added] == ["new.acme.io"]
    (signal,) = recorded
    assert (signal.trigger_path, signal.subject_ref, signal.dedupe_key) == (
        "new_exposure",
        HOST,
        f"new_exposure:tenable:{HOST}:cbom_drift",
    )
    assert signal.evidence["quantum_vulnerable"] is True
    assert signal.evidence["cbom_drift"]["components_total"] == 1


async def test_an_empty_complete_read_clears_the_source_and_records_nothing() -> None:
    db = _Db([])
    counts = await ctem_crypto_store.store_inventory(
        cast(AsyncSession, db), ORG, "tenable", [], critical=lambda _ref: True
    )
    assert counts == {"assets": 0, "components": 0, "drifts": 0, "cleared": 1} and db.added == []
    (clear,) = db.deletes
    assert "NOT IN" not in clear and "'tenable'" in clear


async def test_a_partial_read_keeps_the_refs_it_did_not_carry() -> None:
    db = _Db([])
    counts = await ctem_crypto_store.store_inventory(
        cast(AsyncSession, db), ORG, "tenable", [_rsa()], critical=lambda _ref: True, complete=False
    )
    assert counts["cleared"] == 0 and db.deletes == []
    assert [r.asset_ref for r in db.added] == [HOST]


CERT_OUTPUT = """Subject Name:

Common Name: pay.acme.io

Public Key Info:

Algorithm: RSA Encryption
Key Length: 2048 bits
Public Key Algorithm: RSA Encryption
Signature Algorithm: SHA-256 With RSA Encryption
"""


def _cert_row(state: str = "OPEN") -> dict[str, Any]:
    return {
        "asset": {"uuid": "a-1", "fqdn": [HOST], "hostname": "pay"},
        "plugin": {"id": TENABLE_CERTIFICATE, "name": "SSL Certificate Information", "cve": []},
        "port": {"port": 443, "protocol": "TCP"},
        "state": state,
        "output": CERT_OUTPUT,
    }


def test_the_tenable_export_states_the_certificate_components_of_open_rows() -> None:
    found = tenable_findings.tenable_crypto([_cert_row(), _cert_row("FIXED")])
    assert len(found) == 1
    (item,) = found
    assert (item.asset_ref, item.kind, item.location) == (HOST, inventory.CERTIFICATE, "443/tcp")
    assert item.quantum_vulnerable == inventory.QV_YES


async def test_a_complete_tenable_sync_stores_its_crypto_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.signals import signal_sources as sources
    from app.services.ctem.sources import code_findings as ctem_code_findings

    stored: list[Any] = []

    async def _none(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {}

    async def _reader(_token: str) -> Any:
        return scanner_findings.ScannerRead(findings={}, crypto=[_rsa()])

    async def _record(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"recorded": 0, "closed": 0}

    async def _store(_db: Any, _org: Any, source: str, components: list[Any], *, complete: bool) -> dict[str, int]:
        stored.append((source, len(components), complete))
        return {"assets": 1, "components": 1, "drifts": 0}

    async def _token(*_a: Any, **_k: Any) -> str:
        return "https://cloud.tenable.com||ak||sk"

    class _SyncDb:
        async def get(self, _model: Any, _id: Any) -> Any:
            return SimpleNamespace(user_id=None)

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

    monkeypatch.setattr(sources, "excluded_integrations", _none)
    monkeypatch.setattr("app.services.integration_tools._get_token", _token)
    monkeypatch.setattr(ctem_code_findings, "record_findings", _record)
    monkeypatch.setattr(ctem_crypto_store, "store_inventory", _store)
    monkeypatch.setattr(tenable_findings, "FINDINGS", dataclasses.replace(tenable_findings.FINDINGS, read=_reader))
    integration = str(uuid.uuid4())

    async def _connected_uuid(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"tenable": {integration}}

    monkeypatch.setattr(sources, "platform_connected_ids", _connected_uuid)
    counts = await ctem_scanner_findings.sync_provider(_SyncDb(), "tenable", ORG)  # type: ignore[arg-type]
    assert counts["failed"] == 0
    assert stored == [("tenable", 1, True)]


async def test_a_pass_with_an_unread_integration_keeps_the_stored_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.signals import signal_sources as sources
    from app.services.ctem.sources import code_findings as ctem_code_findings

    stored: list[Any] = []
    first, second = sorted(str(uuid.uuid4()) for _ in range(2))

    async def _none(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {}

    async def _connected(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"tenable": {first, second}}

    reads = iter(
        [
            scanner_findings.ScannerRead(findings={}, crypto=[_rsa()]),
            scanner_findings.ScannerRead(findings={}, error="export cut"),
        ]
    )

    async def _reader(_token: str) -> Any:
        return next(reads)

    async def _record(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"recorded": 0, "closed": 0}

    async def _store(_db: Any, _org: Any, source: str, components: list[Any], *, complete: bool) -> dict[str, int]:
        stored.append((source, len(components), complete))
        return {}

    async def _token(*_a: Any, **_k: Any) -> str:
        return "https://cloud.tenable.com||ak||sk"

    class _SyncDb:
        async def get(self, _model: Any, _id: Any) -> Any:
            return SimpleNamespace(user_id=None)

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

    monkeypatch.setattr(sources, "excluded_integrations", _none)
    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr("app.services.integration_tools._get_token", _token)
    monkeypatch.setattr(ctem_code_findings, "record_findings", _record)
    monkeypatch.setattr(ctem_crypto_store, "store_inventory", _store)
    monkeypatch.setattr(tenable_findings, "FINDINGS", dataclasses.replace(tenable_findings.FINDINGS, read=_reader))
    counts = await ctem_scanner_findings.sync_provider(_SyncDb(), "tenable", ORG)  # type: ignore[arg-type]
    assert counts["failed"] == 1
    assert stored == [("tenable", 1, False)]
