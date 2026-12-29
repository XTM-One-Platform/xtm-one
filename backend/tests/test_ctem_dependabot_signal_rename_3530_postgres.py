"""The one-off rename of the Dependabot signals on PostgreSQL (#3530).

Only ``subject_label`` changes: the reference, dedupe key, state, case link and
``updated_at`` of each signal stay. A dry run writes nothing; a second run
renames nothing; a signal of another source or another organization is never read.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.cases import signal_record
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signals
from tests.scratch_database import scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 3, 1, 0, tzinfo=UTC)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    tables = with_referenced_tables([CtemSignal.__table__])  # type: ignore[list-item]
    async with scratch_database("ctemdepname", tables=tables) as db:
        yield db.sessions


async def _org(session: AsyncSession, name: str) -> uuid.UUID:
    primary = name == "A"
    org = Organization(
        id=uuid.uuid4(),
        name=name,
        role="primary" if primary else "tracked",
        relationship=None if primary else "customer",
    )
    session.add(org)
    await session.flush()
    return org.id


async def _record(session: AsyncSession, org: uuid.UUID, external_id: str, evidence: dict[str, Any]) -> CtemSignal:
    row, _ = await signal_record.record_signal(
        session,
        organization_id=org,
        signal=signals.SignalInput(
            trigger_path="code_flaw",
            source_provider="github" if str(evidence.get("event", "")).startswith("dependabot") else "aikido",
            subject_kind="code",
            subject_ref=str(evidence.get("affected_package") or "pkg"),
            source_external_id=external_id,
            subject_label=str(evidence.get("affected_package") or "pkg"),
            evidence=evidence,
        ),
        recorded_via="listener",
        recorded_by=signals.SYSTEM_ACTOR,
        now=T0,
    )
    return row


def _dependabot(package: str, **facts: str) -> dict[str, Any]:
    return {"event": "dependabot_alert.created", "affected_package": package, "repository": "filigran/xtm-one", **facts}


async def test_the_rename_changes_only_the_label_and_a_second_run_changes_nothing() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session, "A")
        other_org = await _org(session, "B")
        cve = await _record(session, org, "991:1", _dependabot("tar", cve_id="CVE-2026-1234", ghsa_id="GHSA-a"))
        ghsa = await _record(session, org, "991:2", _dependabot("tar", ghsa_id="GHSA-b"))
        bare = await _record(session, org, "991:3", _dependabot("filelock"))
        reopened = await _record(
            session, org, "991:4", {**_dependabot("tar", cve_id="CVE-2026-9"), "event": "dependabot_alert.reopened"}
        )
        aikido = await _record(session, org, "a-1", {"event": "issue.open.created", "affected_package": "tar"})
        elsewhere = await _record(session, other_org, "991:1", _dependabot("tar", cve_id="CVE-2026-1234"))
        cve.state = "watchlist"
        await session.commit()
        before = {
            r.id: (r.subject_ref, r.dedupe_key, r.state, r.case_id, r.updated_at)
            for r in (await session.execute(select(CtemSignal))).scalars()
        }

        dry = await listeners.rename_dependabot_signals(session, org, dry_run=True)
        await session.commit()
        unchanged = {r.id: r.subject_label for r in (await session.execute(select(CtemSignal))).scalars()}

        first = await listeners.rename_dependabot_signals(session, org, dry_run=False)
        await session.commit()
        session.expire_all()
        after = {r.id: r for r in (await session.execute(select(CtemSignal))).scalars()}

        second = await listeners.rename_dependabot_signals(session, org, dry_run=False)
        await session.commit()

    assert (dry["dry_run"], dry["dependabot_signals"], dry["renamed"]) == (True, 4, 4)
    assert {s["to"] for s in dry["sample"]} == {
        "CVE-2026-1234: tar in xtm-one",
        "GHSA-b: tar in xtm-one",
        "filelock in xtm-one",
        "CVE-2026-9: tar in xtm-one",
    }
    assert unchanged[cve.id] == "tar" and unchanged[bare.id] == "filelock"

    assert (first["renamed"], second["renamed"], second["dependabot_signals"]) == (4, 0, 4)
    assert after[cve.id].subject_label == "CVE-2026-1234: tar in xtm-one"
    assert after[ghsa.id].subject_label == "GHSA-b: tar in xtm-one"
    assert after[bare.id].subject_label == "filelock in xtm-one"
    assert after[reopened.id].subject_label == "CVE-2026-9: tar in xtm-one"
    assert after[cve.id].evidence[listeners.DISPLAY_LABEL] is True
    assert listeners.DISPLAY_LABEL not in after[aikido.id].evidence
    assert after[aikido.id].subject_label == "tar"
    assert after[elsewhere.id].subject_label == "tar"
    for signal_id, row in after.items():
        assert (row.subject_ref, row.dedupe_key, row.state, row.case_id, row.updated_at) == before[signal_id]


async def test_the_rename_keeps_evidence_a_sighting_wrote_after_the_read() -> None:
    """A webhook sighting committed between the page read and the update keeps its newer facts."""
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session, "A")
            signal = await _record(session, org, "991:1", _dependabot("tar", cve_id="CVE-2026-1234"))
            await session.commit()

        async def sighting() -> None:
            async with sessions() as other:
                row = await other.get(CtemSignal, signal.id)
                assert row is not None
                row.evidence = {**row.evidence, "severity": "critical"}
                await other.commit()

        async with sessions() as session:
            execute = session.execute
            reads: list[int] = []

            async def execute_then_sight(statement: Any, *args: Any, **kwargs: Any) -> Any:
                result = await execute(statement, *args, **kwargs)
                if not reads:  # the first page read: a sighting commits before the update
                    reads.append(1)
                    await sighting()
                return result

            session.execute = execute_then_sight  # type: ignore[method-assign]
            renamed = await listeners.rename_dependabot_signals(session, org, dry_run=False)
            await session.commit()
        async with sessions() as session:
            row = await session.get(CtemSignal, signal.id)

    assert reads and renamed["renamed"] == 1
    assert row is not None
    assert row.subject_label == "CVE-2026-1234: tar in xtm-one"
    assert row.evidence["severity"] == "critical"
    assert row.evidence[listeners.DISPLAY_LABEL] is True
    assert row.evidence["cve_id"] == "CVE-2026-1234"
