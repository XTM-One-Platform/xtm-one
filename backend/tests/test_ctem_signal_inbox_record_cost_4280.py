# SPDX-License-Identifier: Apache-2.0

"""#4280 slice 2: the signal inbox never waits on an OpenCTI read at record time.

The record-time gate read the software, fixes and scores of each delivery's CVEs from OpenCTI
(15 s lookup timeouts) inside the delivery's 5 s budget: every OpenCTI create/update ran past it
and was retried, never recorded. Inside ``local_record_time_gate`` (the inbox drain) a new signal
that needs such a read is recorded ``new`` for ``drain_new``; a re-sighting is decided on local
reads; a signal that needs none is decided at once, as before.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.ctem.cases import signal_admission
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

NOW = datetime(2026, 12, 8, 13, 0, tzinfo=UTC)


def _row(ref: str, *, state: str = "new", path: str = "surface_drift", kind: str = "asset", evidence=None):
    return SimpleNamespace(
        id=ref,
        organization_id="org",
        state=state,
        trigger_path=path,
        lens="outside",
        subject_kind=kind,
        subject_ref=ref,
        source_provider="opencti",
        source_external_id=None,
        subject_label=None,
        evidence=evidence or {},
        decision=None,
        updated_at=NOW - timedelta(hours=1),
        recorded_by="system",
    )


class _Nested:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _db():
    return SimpleNamespace(begin_nested=lambda: _Nested(), info={})


@pytest.fixture
def calls(monkeypatch):
    seen: list[bool] = []

    async def _evaluate(db, row, **kwargs):
        seen.append(kwargs.get("remote_reads", True))
        row.state = "to_validate"
        row.decision = {"reason_code": "subject_unresolved"}

    async def _off(_db, _lens):
        return False

    from app.services.ctem.scoping import opening_pause

    monkeypatch.setattr(store, "evaluate", _evaluate)
    monkeypatch.setattr(opening_pause, "is_on", _off)
    return seen


def test_a_cve_or_an_opencti_threat_needs_remote_reads():
    assert store.needs_remote_reads(_row("CVE-2024-3400", path="new_vulnerability", kind="vulnerability"))
    assert not store.needs_remote_reads(_row("langfuse.example.com"))


async def test_a_new_cve_signal_is_recorded_new_without_any_read_inside_the_inbox(calls):
    row = _row("CVE-2024-3400", path="new_vulnerability", kind="vulnerability")
    with store.local_record_time_gate():
        pending = await signal_admission.evaluate_after_record(_db(), row, created=True)
    assert calls == []
    assert row.state == "new" and row.decision is None
    assert pending is not None


async def test_a_resighted_cve_signal_is_decided_on_local_reads_inside_the_inbox(calls):
    row = _row("CVE-2024-3400", state="to_validate", path="new_vulnerability", kind="vulnerability")
    with store.local_record_time_gate():
        await signal_admission.evaluate_after_record(_db(), row, created=False)
    assert calls == [False]


async def test_a_signal_without_cve_or_threat_is_decided_at_once_inside_the_inbox(calls):
    row = _row("langfuse.example.com")
    with store.local_record_time_gate():
        await signal_admission.evaluate_after_record(_db(), row, created=True)
    assert calls == [True]
    assert row.state == "to_validate"


async def test_outside_the_inbox_the_gate_reads_remote_as_before(calls):
    row = _row("CVE-2024-3400", path="new_vulnerability", kind="vulnerability")
    await signal_admission.evaluate_after_record(_db(), row, created=True)
    assert calls == [True]


async def test_the_inventory_identifier_index_is_shared_across_delivery_sessions(monkeypatch):
    built: list[str] = []

    async def _load():
        built.append("x")
        return "index"

    with store.shared_reads():
        first = await store._session_cached(_db(), ("inventory-identifiers", "org"), _load)
        second = await store._session_cached(_db(), ("inventory-identifiers", "org"), _load)
    assert first == second == "index"
    assert built == ["x"]


async def test_the_record_time_gate_of_a_cve_delivery_costs_no_remote_time(monkeypatch):
    """Perf guard: with a 1 s OpenCTI read stubbed in, a new CVE signal records in well under 20 ms."""
    from app.services.ctem.assets import cve_software as ctem_cve_software
    from app.services.ctem.scoping import opening_pause

    async def _slow(*_a, **_k):
        import asyncio

        await asyncio.sleep(1.0)
        return (), ctem_cve_software.LOOKUP_FAILED

    async def _profile_of(_db, _org):
        return oc.parse_profile({})

    async def _none(*_a, **_k):
        return None

    async def _scenarios(_db, *, user_id, **_kw):
        return gate.ScenarioIndex()

    async def _off(_db, _lens):
        return False

    monkeypatch.setattr(ctem_cve_software, "cve_software", _slow)
    monkeypatch.setattr(store, "_profile", _profile_of)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(opening_pause, "is_on", _off)
    timings = []
    for n in range(20):
        row = _row(f"CVE-2024-{1000 + n}", path="new_vulnerability", kind="vulnerability")
        started = time.perf_counter()
        with store.local_record_time_gate():
            await signal_admission.evaluate_after_record(_db(), row, created=True)
        timings.append(time.perf_counter() - started)
        assert row.state == "new"
    timings.sort()
    # Target p95 < 100 ms per recorded delivery (#4280); the gate's share must be a small fraction of it.
    assert timings[int(len(timings) * 0.95) - 1] < 0.04
