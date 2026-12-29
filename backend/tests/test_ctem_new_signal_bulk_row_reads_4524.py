# SPDX-License-Identifier: Apache-2.0

"""#4524: after the bulk CVE read, each row still read its threat software and fixed versions one by one.

Each of those reads took its own OpenCTI credential lookup and HTTP client (~0.14 s a row). The prefetch
now gathers every row's threat id and fix CVE list first and reads them per reader with one credential
lookup, one client and a bounded pool, seeding the keys the per-row reads look up.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads, threat_reads
from app.services.ctem.assets import cve_software as cve
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store


class _Session:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {}


@pytest.fixture
def access(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    seen = {"creds": 0}

    async def _creds(*_a: Any, **_kw: Any) -> tuple[str, dict[str, str]]:
        seen["creds"] += 1
        return "https://octi", {}

    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr("app.integrations.providers.opencti.capabilities.attach_probe", lambda h, _u: h)
    return seen


async def test_many_reads_take_one_credential_lookup_and_run_concurrently(access: dict[str, int]) -> None:
    per_read = 0.05

    async def _read(_client: Any, _url: str, _headers: Any) -> str:
        await asyncio.sleep(per_read)
        return "ok"

    reads = {n: _read for n in range(40)}
    started = time.monotonic()
    with cve.read_deadline(time.monotonic() + 5):
        found = await cve.reads_with_access(_Session(), "reader", reads)  # type: ignore[arg-type]
    assert found == dict.fromkeys(range(40), "ok")
    assert access["creds"] == 1
    assert time.monotonic() - started < 40 * per_read / 3


async def test_a_failed_read_answers_none_and_a_cut_one_is_absent(access: dict[str, int]) -> None:
    async def _fail(*_a: Any) -> Any:
        raise RuntimeError("down")

    async def _slow(*_a: Any) -> str:
        await asyncio.sleep(5)
        return "late"

    async def _ok(*_a: Any) -> str:
        return "ok"

    with cve.read_deadline(time.monotonic() + 0.2):
        found = await cve.reads_with_access(
            _Session(),  # type: ignore[arg-type]
            "reader",  # type: ignore[arg-type]
            {"fail": _fail, "slow": _slow, "ok": _ok},
        )
    assert found == {"fail": None, "ok": "ok"}


async def test_no_reader_or_no_access_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(product_credentials, "user_creds", _none)

    async def _never(*_a: Any) -> Any:
        raise AssertionError("read without access")

    assert await cve.reads_with_access(_Session(), None, {"k": _never}) == {}  # type: ignore[arg-type]
    assert await cve.reads_with_access(_Session(), "reader", {"k": _never}) == {}  # type: ignore[arg-type]


def _threat_facts(n: int) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="threat_targets_asset",
        lens="world",
        subject_kind="threat",
        subject_ref=f"intrusion-set--{n:04d}",
        source_provider="opencti",
        evidence={},
    )


def _vuln_facts(n: int) -> gate.SignalFacts:
    ref = f"CVE-2026-{n:04d}"
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=ref,
        source_provider="opencti",
        evidence={"cve": ref},
    )


async def test_the_rows_threats_and_fixes_are_read_in_bulk_and_seeded(
    access: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    threats: list[str] = []
    fixes: list[list[str]] = []

    async def _threat(_client: Any, _url: str, _headers: Any, threat_id: str) -> list[str]:
        threats.append(threat_id)
        return [f"soft-{threat_id}"]

    async def _fixes(_client: Any, _url: str, _headers: Any, cves: list[str]) -> tuple[tuple[str, ...], str]:
        fixes.append(cves)
        return ("2.0",), cve_reads.FIX_SOURCE_REMEDIATES

    async def _unresolved(_profile: Any, _facts: Any, _assets: Any) -> Any:
        return SimpleNamespace(resolved=False)

    async def _needs(_profile: Any, facts: gate.SignalFacts, _assets: Any) -> list[str]:
        return gate.signal_cve_ids(facts.subject_ref, facts.subject_label, facts.evidence)

    rows = [SimpleNamespace(id=f"t{n}", organization_id="org", state="new", facts=_threat_facts(n)) for n in range(3)]
    rows += [SimpleNamespace(id=f"v{n}", organization_id="org", state="new", facts=_vuln_facts(n)) for n in range(4)]
    # Two rows on one threat: one read.
    rows.append(SimpleNamespace(id="t0-again", organization_id="org", state="new", facts=_threat_facts(0)))
    monkeypatch.setattr(threat_reads, "read_threat_software", _threat)
    monkeypatch.setattr(cve_reads, "read_cve_fixes", _fixes)
    monkeypatch.setattr(store, "facts_of", lambda row: row.facts)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    monkeypatch.setattr(
        store, "threat_opencti_id", lambda facts: facts.subject_ref if "--" in facts.subject_ref else ""
    )
    monkeypatch.setattr(store, "resolve_off_loop", _unresolved)
    monkeypatch.setattr(store, "_needs_fixes", _needs)
    db: Any = _Session()
    stats: dict[str, float] = {}
    seeded = await store._prefetch_rows_bulk(
        db,
        rows,  # type: ignore[arg-type]
        profiles={"org": object()},  # type: ignore[dict-item]
        links={"org": object()},  # type: ignore[dict-item]
        release=False,
        deadline=time.monotonic() + 10,
        states=("new",),
        stats=stats,
    )
    assert seeded == 3 + 4
    assert sorted(threats) == [f"intrusion-set--{n:04d}" for n in range(3)]
    assert len(fixes) == 4
    # One credential lookup for the whole pass (#6221 slice 5: the reader's access is kept), never one per row.
    assert access["creds"] == 1
    assert store._session_hit(db, ("threat_software", "reader", "intrusion-set--0001")) == (
        ("soft-intrusion-set--0001",),
        gate.LOOKUP_READ,
    )
    assert store._session_hit(db, ("cve_fixes", "reader", ("CVE-2026-0002",))) == (
        (("2.0",), cve_reads.FIX_SOURCE_REMEDIATES),
        gate.LOOKUP_READ,
    )
    assert stats["row_keys_seeded"] == 7


async def test_a_failed_bulk_read_is_kept_as_the_rows_failure(
    access: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _threat(*_a: Any) -> None:
        return None  # OpenCTI failed

    async def _unresolved(*_a: Any) -> Any:
        return SimpleNamespace(resolved=False)

    async def _no_fix(*_a: Any) -> list[str]:
        return []

    rows = [SimpleNamespace(id="t", organization_id="org", state="new", facts=_threat_facts(1))]
    monkeypatch.setattr(threat_reads, "read_threat_software", _threat)
    monkeypatch.setattr(store, "facts_of", lambda row: row.facts)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    monkeypatch.setattr(store, "threat_opencti_id", lambda facts: facts.subject_ref)
    monkeypatch.setattr(store, "resolve_off_loop", _unresolved)
    monkeypatch.setattr(store, "_needs_fixes", _no_fix)
    db: Any = _Session()
    seeded = await store._prefetch_rows_bulk(
        db,
        rows,  # type: ignore[arg-type]
        profiles={"org": object()},  # type: ignore[dict-item]
        links=None,
        release=False,
        deadline=None,
        states=("new",),
    )
    assert seeded == 0
    assert store._session_hit(db, ("threat_software", "reader", "intrusion-set--0001")) is None
    failed = store._software_hit(db, ("threat_software", "reader", "intrusion-set--0001"))
    assert failed == ((), cve.LOOKUP_FAILED)


async def test_a_resolved_row_reads_no_threat(access: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(*_a: Any) -> Any:
        raise AssertionError("a resolved row's threat was read")

    async def _resolved(*_a: Any) -> Any:
        return SimpleNamespace(resolved=True)

    async def _no_fix(*_a: Any) -> list[str]:
        return []

    rows = [SimpleNamespace(id="t", organization_id="org", state="new", facts=_threat_facts(1))]
    monkeypatch.setattr(threat_reads, "read_threat_software", _never)
    monkeypatch.setattr(store, "facts_of", lambda row: row.facts)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    monkeypatch.setattr(store, "threat_opencti_id", lambda facts: facts.subject_ref)
    monkeypatch.setattr(store, "resolve_off_loop", _resolved)
    monkeypatch.setattr(store, "_needs_fixes", _no_fix)
    seeded = await store._prefetch_rows_bulk(
        _Session(),  # type: ignore[arg-type]
        rows,  # type: ignore[arg-type]
        profiles={"org": object()},  # type: ignore[dict-item]
        links=None,
        release=False,
        deadline=None,
        states=("new",),
    )
    assert seeded == 0
    assert access["creds"] == 0
