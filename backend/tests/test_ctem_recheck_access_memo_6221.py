# SPDX-License-Identifier: Apache-2.0

"""#6221 slice 5: the reader's OpenCTI access and the OpenCRQ reads are resolved once, not once per row or pass.

On ctem.one (build 37c2569, all four earlier slices live) the new-signal recheck still spent 42-55 s a pass in its
prefetch for 1-8 rows prepared: ``row_credentials`` 15.4 s for 18 row reads (every OpenCTI read resolved the
reader's access again: integration query, visibility filter, token mint), ``prepare_opencrq_cves`` 5-13 s and
``prepare_opencrq_connection`` 1-2 s a pass (the OpenCRQ connection, tenant and per-CVE answers were kept per
session, and every pass opens a new one). The access is now kept per reader for ``ACCESS_MEMO_SECONDS``, and the
OpenCRQ answers are shared across the sessions of the bulk caller (``shared_reads``), answered reads only.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest

from app.integrations.providers.opencti import threat_reads
from app.services.ctem.assets import cve_software as cve
from app.services.ctem.assets import threat_software as ctem_threat_software
from app.services.ctem.scoping import scope_gate_store as store
from tests.opencrq_stub import stub_trpc


class _Session:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {}


def _count_creds(
    monkeypatch: pytest.MonkeyPatch, answer: Any = ("https://octi", {"Authorization": "Bearer t"})
) -> list[str]:
    calls: list[str] = []

    async def _creds(_db: Any, user_id: str, provider: str, *, release: bool = True) -> Any:
        calls.append(f"{user_id}:{provider}:{release}")
        return answer

    released: list[Any] = []

    async def _release(db: Any) -> None:
        released.append(db)

    from app.core import database
    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(database, "release_db_connection_before_loop", _release)
    return calls


async def test_twenty_row_reads_of_one_reader_resolve_the_access_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _count_creds(monkeypatch)
    reader = uuid.uuid4()
    started = time.monotonic()
    answers = [await cve.opencti_access(_Session(), reader, release=True) for _ in range(20)]
    assert len(calls) == 1
    assert all(a == ("https://octi", {"Authorization": "Bearer t"}) for a in answers)
    assert time.monotonic() - started < 1.0


async def test_each_reader_keeps_its_own_access(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _count_creds(monkeypatch)
    one, two = uuid.uuid4(), uuid.uuid4()
    await cve.opencti_access(_Session(), one)
    await cve.opencti_access(_Session(), two)
    await cve.opencti_access(_Session(), one)
    assert [c.split(":")[0] for c in calls] == [str(one), str(two)]


async def test_no_access_is_never_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _count_creds(monkeypatch, answer=None)
    reader = uuid.uuid4()
    assert await cve.opencti_access(_Session(), reader) is None
    assert await cve.opencti_access(_Session(), reader) is None
    assert len(calls) == 2


async def test_the_access_is_resolved_again_past_its_window(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _count_creds(monkeypatch)
    reader = uuid.uuid4()
    await cve.opencti_access(_Session(), reader)
    held_at, held = cve._access_memo[str(reader)]
    cve._access_memo[str(reader)] = (held_at - cve.ACCESS_MEMO_SECONDS - 1, held)
    await cve.opencti_access(_Session(), reader)
    assert len(calls) == 2


async def test_a_failed_resolution_is_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = [0]

    async def _creds(*_a: Any, **_kw: Any) -> Any:
        attempts[0] += 1
        raise RuntimeError("token mint failed")

    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    reader = uuid.uuid4()
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await cve.opencti_access(_Session(), reader)
    assert attempts[0] == 2
    assert str(reader) not in cve._access_memo


async def test_the_threat_read_takes_the_kept_access(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _count_creds(monkeypatch)

    async def _read(_client: Any, _url: str, _headers: Any, _threat: str) -> list[str]:
        return ["nginx"]

    monkeypatch.setattr(threat_reads, "read_threat_software", _read)
    monkeypatch.setattr("app.integrations.providers.opencti.capabilities.attach_probe", lambda h, _u: h)
    reader = uuid.uuid4()
    for threat in ("t1", "t2", "t3"):
        found, how = await ctem_threat_software.threat_software(_Session(), reader, threat)
        assert how == ctem_threat_software.LOOKUP_READ
        assert found == ("nginx",)
    assert len(calls) == 1


def _wire_opencrq(monkeypatch: pytest.MonkeyPatch, *, fail: set[str] | None = None) -> dict[str, int]:
    counts = {"connection": 0, "tenant": 0, "cve": 0}
    failing = fail or set()

    async def _connection(_db: Any, _user: str) -> tuple[str, dict[str, str]]:
        counts["connection"] += 1
        return "https://crq", {}

    async def _tenants(_url: str, _headers: Any) -> tuple[list[dict[str, str]], None]:
        counts["tenant"] += 1
        return [{"id": "tenant-1", "name": "T"}], None

    async def _trpc(_url: str, _headers: Any, _proc: str, _what: str, *, input: dict, tenant_id: str) -> Any:
        counts["cve"] += 1
        if input["cveId"] in failing:
            return None, "unavailable"
        return {"cvss": 7.5, "epss": 0.2}, None

    from app.integrations.providers.opencrq import risk_scenarios
    from app.services.inventory import opencrq_primary_assets

    monkeypatch.setattr(opencrq_primary_assets, "_opencrq_connection", _connection)
    monkeypatch.setattr(risk_scenarios, "tenants", _tenants)
    stub_trpc(monkeypatch, _trpc)
    return counts


async def test_the_opencrq_reads_serve_every_pass_of_the_bulk_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = _wire_opencrq(monkeypatch)
    reader = uuid.uuid4()
    kept: dict[tuple[Any, ...], tuple[float, Any]] = {}
    for _ in range(3):  # three passes, each on a new session, sharing the caller's kept reads
        with store.shared_reads(kept):
            found, how = await store.read_opencrq_scores(_Session(), user_id=reader, cves=["CVE-2026-0001"])
        assert found == (7.5, 0.2)
        assert how == store.gate.LOOKUP_READ
    assert counts == {"connection": 1, "tenant": 1, "cve": 1}


async def test_a_cve_opencrq_did_not_answer_is_read_again_by_the_next_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = _wire_opencrq(monkeypatch, fail={"CVE-2026-0002"})
    reader = uuid.uuid4()
    kept: dict[tuple[Any, ...], tuple[float, Any]] = {}
    for _ in range(2):
        with store.shared_reads(kept):
            await store.read_opencrq_scores(_Session(), user_id=reader, cves=["CVE-2026-0001", "CVE-2026-0002"])
    # The answered CVE is read once; the one OpenCRQ did not answer is read at each pass, never kept.
    assert counts["cve"] == 3
    assert ("opencrq_cve", reader, "CVE-2026-0002") not in kept
    assert ("opencrq_cve", reader, "CVE-2026-0001") in kept
