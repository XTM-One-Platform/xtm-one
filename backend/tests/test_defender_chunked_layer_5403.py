# SPDX-License-Identifier: Apache-2.0

"""A large read is written to the findings layer and routed chunk by chunk (#5403, reopened).

#5421 streamed the Defender export, but ``record_findings`` still built the layer rows of the whole read in one pass
(``exposure_findings.rows_of_read``) before the routing: on builds carrying it a ~150,000-finding read was still
OOM-killed on a 2 GiB worker. The read is now written, routed and released by chunks of
``ctem_code_findings.LAYER_CHUNK`` findings, each asset whole, so its peak is one chunk whatever the tenant size.
"""

from __future__ import annotations

import tracemalloc
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.services import exposure_findings
from app.services.ctem.cases import code_finding_events, member_close, signal_admission, signal_record
from app.services.ctem.scoping import pending_events
from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
from app.services.ctem.signals import signal_sources as ctem_signal_sources
from app.services.ctem.sources import code_findings as ctem_code_findings

ORG = uuid.uuid4()
DEVICES = 300
PER_DEVICE = 500  # 150,000 findings


def _finding(device: int, n: int) -> dict[str, Any]:
    machine = f"{device:040x}"
    cve = f"CVE-2026-{10000 + n}"
    return {
        "external_id": f"{machine}:{cve}:microsoft/edge_chromium-based",
        "cve_id": cve,
        "vendor": "microsoft",
        "product": "edge_chromium-based",
        "version": "122.0.2365.66",
        "severity": "High",
        "device_id": machine,
        "device_name": f"ws-{device}.corp.example",
        "identity_keys": [f"ws-{device}.corp.example"],
    }


def _read(devices: int = DEVICES, per_device: int = PER_DEVICE) -> dict[str, list[dict[str, Any]]]:
    return {f"{d:040x}": [_finding(d, n) for n in range(per_device)] for d in range(devices)}


class _Db:
    def __init__(self) -> None:
        self.sync_session = object()
        self.commits = 0

    async def execute(self, _statement: Any) -> Any:
        """No device of the read is a replaced EDR record (#6688)."""
        return SimpleNamespace(all=list)

    @asynccontextmanager
    async def begin_nested(self):
        yield

    async def commit(self) -> None:
        self.commits += 1

    def expunge_all(self) -> None:
        return None


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    seen: dict[str, Any] = {"layer_calls": [], "routed": 0, "closed": 0, "used": 0, "cap_seen": []}

    async def _record(_db: Any, **_kw: Any) -> tuple[Any, bool]:
        seen["routed"] += 1
        return SimpleNamespace(id=uuid.uuid4()), True

    async def _gate(_db: Any, _signal: Any, *, created: bool) -> pending_events.PendingEvents:
        return pending_events.PendingEvents()

    async def _prepare(_db: Any, _org: Any) -> None:
        return None

    async def _stored(_db: Any, _org: Any, projects: set[str], _provider: str) -> set[str]:
        return {f"{p}:CVE-1999-00001:x/y" for p in projects}

    async def _close(_db: Any, **_kw: Any) -> int:
        seen["closed"] += 1
        return 1

    async def _layer(_db: Any, **kw: Any) -> exposure_findings.RecordResult:
        rows = kw["rows"]
        size = sum(len(items) for items in rows.values())
        seen["layer_calls"].append(size)
        seen["cap_seen"].append(kw.get("written_before"))
        return exposure_findings.RecordResult(written=size)

    async def _used(_db: Any, **kw: Any) -> int:
        keys = list(kw["finding_keys"])
        seen["used"] += len(keys)
        return len(keys)

    async def _excluded(_db: Any, _org: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(ctem_scope_gate_store, "prepare_shared_reads", _prepare)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(member_close, "close_signal_members", _close)
    monkeypatch.setattr(exposure_findings, "record", _layer)
    monkeypatch.setattr(exposure_findings, "mark_used", _used)
    monkeypatch.setattr(ctem_signal_sources, "excluded_sources", _excluded)
    monkeypatch.setattr(code_finding_events, "publish_after_commit", lambda _db, _p: None)
    return seen


def test_assets_are_chunked_whole_and_never_past_the_chunk() -> None:
    findings = {"a": [{}] * 6, "b": [{}] * 3, "c": [{}] * 4, "big": [{}] * 25, "d": [{}] * 1}
    assert ctem_code_findings.asset_chunks(findings, 10) == [["a", "b"], ["c"], ["big"], ["d"]]
    assert ctem_code_findings.asset_chunks({}, 10) == []


async def test_a_read_of_150000_findings_is_written_and_routed_by_chunks(wired: dict[str, Any]) -> None:
    findings = _read()
    db = _Db()
    counts = await ctem_code_findings.record_findings(
        db,  # type: ignore[arg-type]
        findings,
        organization_id=ORG,
        spec=ctem_code_findings.DEFENDER_TVM,
        layer_committed=False,
        batch_size=1000,
        consume=True,
    )
    total = DEVICES * PER_DEVICE
    assert counts["routed"] == total and counts["recorded"] == total and wired["routed"] == total
    # Every layer write holds at most one chunk; together they wrote the whole read, the cap counting the chunks before.
    assert max(wired["layer_calls"]) <= ctem_code_findings.LAYER_CHUNK and sum(wired["layer_calls"]) == total
    assert len(wired["layer_calls"]) == total // ctem_code_findings.LAYER_CHUNK
    assert wired["cap_seen"] == [n * ctem_code_findings.LAYER_CHUNK for n in range(len(wired["layer_calls"]))]
    # Every finding stamped used and the gone ones closed once every chunk was routed, one per device.
    assert wired["used"] == total and counts["closed"] == DEVICES and db.commits == total // 1000
    # The caller's mapping is released as the routing goes.
    assert findings == {}


async def test_the_memory_held_by_the_read_is_bounded_by_one_chunk(wired: dict[str, Any]) -> None:
    def _rows_bytes(devices: int) -> int:
        part = _read(devices)
        tracemalloc.start()
        rows = exposure_findings.rows_of_read(
            part, ctem_code_findings.DEFENDER_TVM.fields, trigger_path=ctem_code_findings.DEFENDER_TVM.trigger_path
        )
        size = tracemalloc.get_traced_memory()[0]
        tracemalloc.stop()
        del rows, part
        return size

    one_chunk = _rows_bytes(ctem_code_findings.LAYER_CHUNK // PER_DEVICE)
    whole = one_chunk * (DEVICES * PER_DEVICE // ctem_code_findings.LAYER_CHUNK)
    findings = _read()
    tracemalloc.start()
    counts = await ctem_code_findings.record_findings(
        _Db(),  # type: ignore[arg-type]
        findings,
        organization_id=ORG,
        spec=ctem_code_findings.DEFENDER_TVM,
        batch_size=1000,
        consume=True,
    )
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert "error" not in counts and counts["routed"] == DEVICES * PER_DEVICE
    # The layer rows of the whole read are 15 chunks; the read never holds more than a few chunks' worth at once.
    assert peak < 3 * one_chunk < whole / 4


async def test_a_read_past_the_layer_cap_closes_no_gone_finding_in_a_later_chunk(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    closes: list[bool] = []

    async def _layer(_db: Any, **kw: Any) -> exposure_findings.RecordResult:
        closes.append(kw["close_gone"])
        size = sum(len(items) for items in kw["rows"].values())
        if len(closes) == 1:
            # The first chunk reaches the cap: what is left of it is skipped.
            return exposure_findings.RecordResult(written=size - 1, skipped=1)
        return exposure_findings.RecordResult(written=size)

    monkeypatch.setattr(exposure_findings, "record", _layer)
    counts = await ctem_code_findings.record_findings(
        _Db(),  # type: ignore[arg-type]
        _read(40),
        organization_id=ORG,
        spec=ctem_code_findings.DEFENDER_TVM,
        layer_committed=False,
        batch_size=1000,
    )
    assert closes == [True, False]
    assert "error" not in counts
