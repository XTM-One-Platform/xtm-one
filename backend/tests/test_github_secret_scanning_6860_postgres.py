# SPDX-License-Identifier: Apache-2.0

"""#6860 on PostgreSQL: open secret scanning alerts become signals and findings, and each alert list closes its own."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.integrations.providers.github.code_findings import CODE_SCANNING, DEPENDABOT, SECRET_SCANNING
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding as F
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.cases import source_events
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.sources import code_findings as ccf
from app.services.inventory.connectors import code
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

ORG = uuid.uuid4()
INTEGRATION = str(uuid.uuid4())
REPO = {"id": 4242, "name": "api", "full_name": "acme/api", "private": True, "owner": {"login": "acme"}}
SOURCE = "github:listener:secret_scanning"
SECRET_VALUE = "leaked-value-never-kept"
ALL_LISTS = (DEPENDABOT, CODE_SCANNING, SECRET_SCANNING)


def _secret(number: int) -> dict[str, Any]:
    """Two of them are the same secret type in the same repository: they stay two findings."""
    return {
        "number": number,
        "secret_type": "aws_access_key_id",
        "secret_type_display_name": "AWS Access Key",
        "secret": SECRET_VALUE,
        "html_url": f"https://github.com/acme/api/security/secret-scanning/{number}",
    }


DEPENDABOT_ALERT = {
    "number": 7,
    "dependency": {"package": {"name": "jinja2", "ecosystem": "pip"}, "manifest_path": "requirements.txt"},
    "security_advisory": {"ghsa_id": "GHSA-aaaa-bbbb-cccc", "cve_id": "CVE-2026-1111", "severity": "high"},
}


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    """The scratch database, and the source switched on or off on its path."""
    async with scratch_database("secrets6860", tables=ALL_TABLES, extensions=("vector",)) as db:

        async def _set_up(*, on: bool) -> ScratchDatabase:
            switch = {"included": {"credential_leak": [SOURCE]}} if on else {}
            async with db.sessions() as session:
                session.add(Organization(id=ORG, name="A", role="primary", relationship=None))
                await session.flush()
                session.add(
                    OrganizationProfileRecord(
                        organization_id=ORG, revision=1, profile={"signal_sources": switch}, source="api"
                    )
                )
                await session.commit()
            return db

        sources.forget_exclusions()
        yield _set_up
        sources.forget_exclusions()


async def _daily_read(
    db: ScratchDatabase, *, secrets: tuple[int, ...] = (), dependabot: bool = True, lists: tuple[str, ...] = ALL_LISTS
) -> None:
    """One read of the repository, only *lists* of it read whole, recorded as the findings reader records it."""
    alerts = [(SECRET_SCANNING, _secret(n)) for n in secrets]
    if dependabot:
        alerts.append((DEPENDABOT, DEPENDABOT_ALERT))
    read = code.CodeFindingsRead(
        findings={"acme/api": [{"kind": k, "alert": a, "repository": REPO} for k, a in alerts if k in lists]},
        scopes={"acme/api": {f"4242:{kind}" for kind in lists}},
    )
    async with db.sessions() as session:
        for spec in ccf.specs_of("github"):
            findings, covers = ccf.of_spec(read, spec)
            done = await ccf.record_findings(
                session,
                findings,
                organization_id=ORG,
                spec=spec,
                integration_id=INTEGRATION,
                layer_committed=True,
                batch_size=spec.batch_size,
                covers=covers,
            )
            assert not done.get("error") and not done.get("layer_error"), done
            await session.commit()


async def _deliver(db: ScratchDatabase, number: int, action: str = "created") -> None:
    await source_events.note_event(
        "github",
        f"secret_scanning_alert.{action}",
        {"action": action, "alert": _secret(number), "repository": REPO},
        verified=True,
        session_factory=db.sessions,
        integration_id=INTEGRATION,
    )


async def _findings(db: ScratchDatabase) -> dict[str, str]:
    async with db.sessions() as session:
        rows = (await session.execute(select(F))).scalars().all()
        assert SECRET_VALUE not in json.dumps(
            [{c.name: str(getattr(r, c.name)) for c in F.__table__.columns} for r in rows]
        )
        return {str(row.external_id): str(row.state) for row in rows}


async def _signals(db: ScratchDatabase) -> list[CtemSignal]:
    async with db.sessions() as session:
        rows = list((await session.execute(select(CtemSignal).order_by(CtemSignal.source_external_id))).scalars())
        assert SECRET_VALUE not in json.dumps([row.evidence for row in rows])
        return rows


async def test_an_alert_older_than_the_webhook_gives_one_signal_and_a_delivery_no_second(store: Any) -> None:
    db = await store(on=True)
    await _daily_read(db, secrets=(5, 6))
    assert await _findings(db) == {"4242:7": "open", "4242:secret:5": "open", "4242:secret:6": "open"}
    signals = await _signals(db)
    assert [s.source_external_id for s in signals] == ["4242:secret:5", "4242:secret:6"]
    assert {s.trigger_path for s in signals} == {"credential_leak"}
    assert {s.evidence["xtm_source_key"] for s in signals} == {SOURCE}

    await _deliver(db, 5)
    await _daily_read(db, secrets=(5, 6))
    assert [s.id for s in await _signals(db)] == [s.id for s in signals]
    assert len(await _findings(db)) == 3


async def test_a_source_switched_off_records_no_signal(store: Any) -> None:
    db = await store(on=False)
    await _daily_read(db, secrets=(5,))
    assert await _signals(db) == []
    assert (await _findings(db))["4242:secret:5"] == "open"


async def test_a_read_closes_only_the_lists_it_read_whole(store: Any) -> None:
    db = await store(on=True)
    await _deliver(db, 5)
    await _deliver(db, 6)
    others = (DEPENDABOT, CODE_SCANNING)
    await _daily_read(db, lists=others)
    assert await _findings(db) == {"4242:7": "open", "4242:secret:5": "open", "4242:secret:6": "open"}

    # The reverse: a complete secret read leaves the Dependabot finding, and closes the one resolved secret alone.
    await _daily_read(db, secrets=(6,), lists=(SECRET_SCANNING,))
    assert await _findings(db) == {"4242:7": "open", "4242:secret:5": "fixed", "4242:secret:6": "open"}

    await _daily_read(db, secrets=(6,), dependabot=False)
    assert await _findings(db) == {"4242:7": "fixed", "4242:secret:5": "fixed", "4242:secret:6": "open"}


async def test_an_unpublished_advisory_keeps_nothing(store: Any) -> None:
    db = await store(on=True)
    advisory = {"ghsa_id": "GHSA-aaaa-bbbb-cccc", "state": "triage", "summary": "private report", "severity": "high"}
    for action in ("reported", "published"):
        recorded = await source_events.note_event(
            "github",
            f"repository_advisory.{action}",
            {"action": action, "repository_advisory": advisory, "repository": REPO},
            verified=True,
            session_factory=db.sessions,
            integration_id=INTEGRATION,
        )
        assert not recorded
    assert await _signals(db) == [] and await _findings(db) == {}
