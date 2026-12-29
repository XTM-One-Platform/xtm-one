# SPDX-License-Identifier: Apache-2.0

"""#7007 on PostgreSQL: a busy device's related signals are matched before the read is cut.

A device with more signals than ``RELATED_READ_LIMIT`` gives each row the ones about its finding, whatever their ids,
and both reads (one row, a batch) answer the same list.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signal_filter_keys as keys
from tests.scratch_database import scratch_database

pytestmark = pytest.mark.integration

ORG = uuid.UUID("00000000-0000-4000-8000-000000007007")
HOST = "Lapt-0042"
#: More unrelated signals than either read keeps, every id before those of the signals that matter.
NOISE = 3 * store.RELATED_READ_LIMIT
CVE = "CVE-2026-1111"


def _id(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def _signal(n: int, evidence: dict[str, Any], **over: Any) -> CtemSignal:
    values: dict[str, Any] = {
        "id": _id(n),
        "organization_id": ORG,
        "trigger_path": "new_exposure",
        "lens": "outside",
        "source_provider": "scanner",
        "subject_kind": "asset",
        "subject_ref": HOST,
        "evidence": evidence,
        "dedupe_key": f"k-{n}",
        "state": "to_validate",
        "recorded_via": "listener",
        "recorded_by": "system",
    }
    return CtemSignal(**{**values, **over})


@asynccontextmanager
async def _device(*signals: CtemSignal, derived: bool = True) -> AsyncIterator[Any]:
    """A session on a device holding *signals*; *derived*: the filter key trigger fills ``named_cves``."""
    async with scratch_database("samefinding7007", tables=[Base.metadata.tables["ctem_signals"]]) as db:
        if derived:
            async with db.engine.begin() as conn:
                await conn.run_sync(keys.install)
        async with db.sessions() as session:
            session.add(Organization(id=ORG, name="A", role="primary", relationship=None))
            await session.flush()
            session.add_all(signals)
            await session.commit()
        async with db.sessions() as session:
            yield session


def _noise(start: int = 1, count: int = NOISE) -> list[CtemSignal]:
    return [
        _signal(n, {"cves": [f"CVE-2025-{10_000 + n}"], "software": ["Browser"]}, lens="world")
        for n in range(start, start + count)
    ]


async def _both(session: Any, row_ids: list[int]) -> list[list[gate.RelatedSignal]]:
    """The related signals of each row, read alone and in a batch: the two must agree."""
    rows = [await session.get(CtemSignal, _id(n)) for n in row_ids]
    alone = [await store.related_signals(session, row) for row in rows]
    with store.decide_reads_per_pass(rows, read_until=time.monotonic() + 60.0) as held:
        await store.prepare_related(session, held)
        assert not held.unread and not held.fallback
        batch = [await store.related_signals(session, row) for row in rows]
    assert batch == alone
    return alone


def _split(row: CtemSignal, related: list[gate.RelatedSignal]) -> tuple[list[int], int]:
    same, context = gate.split_related(store.facts_of(row), related)
    return [uuid.UUID(r.id).int for r in same], len(context)


@pytest.mark.parametrize("derived", [True, False])
async def test_the_signal_that_matters_is_read_past_a_hundred_others(derived: bool) -> None:
    signals = [
        *_noise(),
        _signal(9001, {"new_port": "8443/tcp"}),
        _signal(9002, {"port": 8443, "verdict": "exploitable"}, trigger_path="proven_exploitable", lens="inside"),
        _signal(9003, {"cves": [CVE]}),
        _signal(9004, {"cve_id": CVE.lower(), "verdict": "not_affected"}, lens="world"),
        _signal(9005, {"services": ["Remote Désk"]}),
        _signal(9006, {"services": [{"port": 3389, "name": "remote désk"}]}, lens="inside"),
        _signal(9007, {"source_finding_id": 'f"7/é'}),
        _signal(9008, {"source_finding_id": 'f"7/é'}, trigger_path="proven_exploitable", lens="inside"),
        _signal(9009, {"summary": "a tunnel client was seen"}),
        _signal(9010, {"software": ["Tunnel Client"]}),
        _signal(9011, {"software": ["tunnel  client"]}, lens="inside"),
    ]
    async with _device(*signals, derived=derived) as session:
        ids = [9001, 9003, 9005, 9007, 9009, 9010]
        found = await _both(session, ids)
        rows = [await session.get(CtemSignal, _id(n)) for n in ids]
        matched = [_split(row, related)[0] for row, related in zip(rows, found, strict=True)]
    assert matched == [[9002], [9004], [9006], [9008], [], [9011]]
    assert all(len(related) == store.RELATED_READ_LIMIT for related in found)
    assert found[0][0].verdict == "exploitable" and found[1][0].verdict == "not_affected"


async def test_a_dismissed_signal_is_context_whatever_it_names() -> None:
    dismissed = _signal(
        2, {"port": 443}, lens="inside", state="discarded", decision={"reason_code": store.DISMISSED_CODE}
    )
    discarded = _signal(3, {"port": 443}, lens="world", state="discarded", decision={"reason_code": "asset_not_seen"})
    async with _device(_signal(1, {"port": 443}), dismissed, discarded) as session:
        [related] = await _both(session, [1])
        row = await session.get(CtemSignal, _id(1))
        assert _split(row, related) == ([3], 1)


async def test_a_page_full_of_look_alikes_is_read_on() -> None:
    """The database narrows on text: 300 signals that write the number elsewhere never hide the one on the port."""
    look_alikes = [_signal(n, {"port": 22, "seen": [8443]}, lens="world") for n in range(1, NOISE + 1)]
    async with _device(*look_alikes, _signal(9001, {"port": 8443}), _signal(9002, {"port": 8443})) as session:
        [related] = await _both(session, [9001])
        row = await session.get(CtemSignal, _id(9001))
        assert _split(row, related)[0] == [9002]


async def test_more_matches_than_the_limit_answer_the_limit_in_both_reads() -> None:
    signals = [_signal(n, {"port": 443}) for n in range(1, NOISE + 1)]
    async with _device(*signals) as session:
        for related in await _both(session, [1, 150, NOISE]):
            assert len(related) == store.RELATED_READ_LIMIT


@pytest.mark.parametrize("around", [1, 2])
async def test_look_alikes_never_change_the_context(around: int) -> None:
    """Fewer look-alikes than a page, by ids past the others': alone or in a batch, the context is the first by id."""
    alike = [_signal(5000 + n, {"port": 22, "seen": [8443]}) for n in range(around * store.RELATED_READ_LIMIT - 10)]
    async with _device(*_noise(), *alike, _signal(9001, {"port": 8443}), _signal(9002, {"port": 22})) as session:
        await _both(session, [9001, 9002])


async def test_a_recorder_reads_their_own_signals_on_a_device() -> None:
    mine, theirs = str(uuid.UUID(int=77)), str(uuid.UUID(int=78))
    signals = [
        _signal(1, {"port": 443}, recorded_by=mine, recorded_by_agent_id=None),
        _signal(2, {"port": 443}, recorded_by=mine),
        _signal(3, {"port": 443}, recorded_by=theirs),
    ]
    async with _device(*signals) as session:
        [related] = await _both(session, [1])
    assert [uuid.UUID(r.id).int for r in related] == [2]


async def test_the_statement_timeout_is_given_back_and_a_late_read_defers(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import text

    async with _device(*_noise(), _signal(9001, {"port": 443})) as session:
        row = await session.get(CtemSignal, _id(9001))
        before = (await session.execute(text("SHOW statement_timeout"))).scalar()
        await store.related_signals(session, row)
        assert (await session.execute(text("SHOW statement_timeout"))).scalar() == before
        monkeypatch.setattr(store, "RELATED_READ_SECONDS", 0.0)
        with pytest.raises(store.RelatedReadUnfinishedError):
            await store.related_signals(session, row)


async def test_the_device_read_is_one_index_descent() -> None:
    from sqlalchemy import event, text

    elsewhere = [_signal(n, {}, subject_ref=f"host-{n}") for n in range(20_000, 23_000)]
    async with _device(*_noise(), _signal(9001, {"port": 443}), *elsewhere) as session:
        await session.execute(text("ANALYZE ctem_signals"))
        row = await session.get(CtemSignal, _id(9001))
        plans: list[dict[str, Any]] = []

        def explain(conn: Any, _cur: Any, statement: str, parameters: Any, _ctx: Any, _many: Any) -> None:
            if "FROM ctem_signals" in statement and not statement.startswith("EXPLAIN"):
                explained = conn.exec_driver_sql(f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters)
                plans.append(explained.scalar_one()[0]["Plan"])

        engine = session.bind.sync_engine
        event.listen(engine, "before_cursor_execute", explain)
        try:
            await store.related_signals(session, row)
        finally:
            event.remove(engine, "before_cursor_execute", explain)
    assert len(plans) == 1
    assert str(plans[0]).count("ix_ctem_signals_org_subject_id") == 1 and "Seq Scan" not in str(plans[0])
