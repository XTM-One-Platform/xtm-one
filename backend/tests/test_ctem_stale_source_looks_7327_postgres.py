# SPDX-License-Identifier: Apache-2.0

"""#7327 on PostgreSQL: the stale signals and cases an earlier build raised while nobody looked are taken back.

The signals are raised by the evaluation itself with its new rule off, as the earlier build did, then the pass runs.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.organization_profile import OrganizationContextSync, OrganizationProfileRecord
from app.services.ctem.assets import source_looks
from app.services.ctem.cases import case_publish
from app.services.ctem.cases import inventory_staleness as staleness
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
OLD = NOW - timedelta(days=40)


def _sync(source: str, **kw: Any) -> OrganizationContextSync:
    values: dict[str, Any] = {"frequency": "daily", "last_run_at": NOW - timedelta(hours=1), **kw}
    return OrganizationContextSync(id=uuid.uuid4(), section="assets", source=source, last_result={}, **values)


def _signal(org: uuid.UUID, name: str, provider: str, path: str) -> CtemSignal:
    return CtemSignal(
        organization_id=org,
        trigger_path=path,
        lens="inside",
        source_provider=provider,
        subject_kind="asset",
        subject_ref=name,
        dedupe_key=f"{path}:{provider}:{name}",
        state="watchlist",
        recorded_via="listener",
        recorded_by="system",
        last_seen_at=NOW - timedelta(days=2),
    )


async def test_what_nobody_looked_for_is_withdrawn_and_what_is_gone_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _quiet(*_a: Any, **_k: Any) -> int:
        return 0

    async def _no_sightings(*_a: Any, **_k: Any) -> dict[str, datetime]:
        return {}

    for name in ("_keep", "_save_cursor", "_clear_cursor", "release_pass_slot"):
        monkeypatch.setattr(staleness, name, _quiet)
    monkeypatch.setattr(case_publish, "publish_pending", _quiet)
    async with scratch_database("ctemlooks7327", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
            session.add(org)
            await session.flush()
            session.add(OrganizationProfileRecord(organization_id=org.id, revision=1, profile={}, source="api"))
            syncs = {
                "daily": _sync("intune"),
                "once": _sync("defender", frequency="once", last_run_at=NOW - timedelta(days=18)),
                "off": _sync("jamf", enabled=False, last_run_at=NOW - timedelta(days=18)),
            }
            session.add_all(syncs.values())
            # name -> its sync, its criticality.
            estate = {
                "gone": ("daily", "high"),
                "in-a-finding": ("daily", "high"),
                "in-a-signal": ("daily", "high"),
                "in-a-held-finding": ("daily", "high"),
                "silent-sensor": ("daily", "high"),
                "one-off": ("once", "high"),
                "one-off-unrated": ("once", "unknown"),
                "off": ("off", "high"),
            }
            assets = {name: uuid.uuid4() for name in estate}
            session.add_all(
                OrganizationAsset(id=a, organization_id=org.id, canonical_key=n, name=n, name_key=n, fields={})
                for n, a in assets.items()
            )
            await session.flush()
            session.add_all(
                OrganizationAssetRecord(
                    organization_id=org.id,
                    source=syncs[sync].source,
                    external_id=name,
                    sync_id=str(syncs[sync].id),
                    asset_id=assets[name],
                    name=name,
                    name_key=name,
                    category="host",
                    criticality=criticality,
                    fields={"hostname": name, "criticality": criticality},
                    last_seen_at=OLD,
                )
                for name, (sync, criticality) in estate.items()
            )
            for name, held in (("in-a-finding", None), ("in-a-held-finding", NOW)):
                session.add(
                    ExposureFinding(
                        organization_id=org.id,
                        source_provider="intune",
                        asset_key=name,
                        finding_key="CVE-2026-0001",
                        kind="vulnerability",
                        asset_id=assets[name],
                        last_seen_at=NOW - timedelta(days=1),
                        held_at=held,
                    )
                )
            session.add(_signal(org.id, "in-a-signal", "intune", "new_exposure"))
            session.add(_signal(org.id, "silent-sensor", "intune", "blind_spot"))
            await session.commit()

        async def _raised() -> dict[str, str]:
            async with db.sessions() as session:
                rows = await session.execute(select(CtemSignal).where(CtemSignal.trigger_path == "stale_asset"))
                return {s.subject_ref: s.state for s in rows.scalars()}

        with monkeypatch.context() as earlier:
            earlier.setattr(source_looks, "withheld", lambda *_a: "")
            earlier.setattr(source_looks, "sightings", _no_sightings)
            async with db.sessions() as session:
                await staleness.evaluate(session, organization_id=org.id, profile=None, now=NOW)
        assert set(await _raised()) == set(estate)
        # Two whole cases, and one that a device really gone keeps open.
        members = {"one-off": ["one-off"], "gone": ["gone"], "mixed": ["off", "silent-sensor"]}
        async with db.sessions() as session:
            rows = await session.execute(select(CtemSignal).where(CtemSignal.trigger_path == "stale_asset"))
            raised = {s.subject_ref: s for s in rows.scalars()}
            for title, names in members.items():
                case = CtemCase(
                    id=uuid.uuid4(),
                    organization_id=org.id,
                    title=title,
                    remediation_kind="other",
                    trigger_path="stale_asset",
                )
                session.add(case)
                await session.flush()
                for name in names:
                    raised[name].case_id, raised[name].state = case.id, "case_opened"
                    session.add(
                        CtemCaseIssue(case_id=case.id, source="signal", external_id=str(raised[name].id), open=True)
                    )
            await session.commit()

        async with db.sessions() as session:
            out = await staleness.run_due_pass(session, org.id, None)
        assert out["unseen"] == 3 and out["seen_in_findings"] == 2
        assert (out["withheld_sync_once"], out["withheld_sync_off"], out["withheld_sync_late"]) == (2, 1, 0)
        # The held finding and the blind spot are no sighting: those devices stay, as the one really gone.
        states = await _raised()
        assert {n for n, state in states.items() if state == "discarded"} == {
            "in-a-finding",
            "in-a-signal",
            "one-off-unrated",
        }
        assert out["withdrawn"] == {"signals": 3, "cases": 1}
        async with db.sessions() as session:
            cases = {c.title: c for c in (await session.execute(select(CtemCase))).scalars()}
            assert (cases["one-off"].state, cases["one-off"].resolution_kind) == ("resolved", "not_relevant")
            assert "resolved" not in {c.state for title, c in cases.items() if title != "one-off"}
            issues = await session.execute(select(CtemCaseIssue.external_id).where(CtemCaseIssue.open.is_(True)))
            assert set(issues.scalars()) == {str(raised[n].id) for n in ("gone", "silent-sensor")}

        # The sync repeats and reads: the device it does not return is raised again, on a new signal.
        async with db.sessions() as session:
            again = await session.get(OrganizationContextSync, syncs["once"].id)
            assert again is not None
            again.frequency, again.last_run_at = "daily", datetime.now(UTC)
            await session.commit()
            out = await staleness.run_due_pass(session, org.id, None)
        assert out["withheld_sync_once"] == 0 and out["unseen"] == 5 and out["withdrawn"] == {"signals": 0, "cases": 0}
