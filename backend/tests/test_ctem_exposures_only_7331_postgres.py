# SPDX-License-Identifier: Apache-2.0

"""#7331 on PostgreSQL: the stored notes go and the CVE rows are keyed again, no case touched; a source's own state."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select

from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.ctem_signal_source import CtemSignalSource
from app.models.exposure_finding import ExposureIntake
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.user import User
from app.services import exposure_findings as ef
from app.services.ctem.signals import signal_sources as sources
from app.services.openaev_trigger_provisioning import STATE_KEY
from tests import test_ctem_held_close_6580_postgres as cases
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_exposure_findings_listed_6867_postgres import MINE, _listed, _raw, _World

pytestmark = pytest.mark.integration
CVE = "CVE-2024-6387"


@pytest.fixture
async def world() -> AsyncIterator[_World]:
    ef.forget_intake()
    async with scratch_database("exposuresonly", tables=ALL_TABLES, extensions=("vector",)) as db:
        world = _World(db)
        async with db.sessions() as session:
            await cases._case(session, cases._signal(world.org, "9", ghsa="CVE-2026-1"), state="analyzing")
            session.add(Integration(id=uuid.UUID(MINE), provider="openaev", name="OpenAEV", is_company_managed=True))
            await session.commit()
        yield world
    ef.forget_intake()


async def _signal(world: _World, issue: str, *, in_case: bool = False, **decision: Any) -> None:
    async with world.sessions() as session:
        case = (await session.execute(select(CtemCase))).scalar_one()
        signal = cases._signal(world.org, issue, ghsa="CVE-2026-1")
        signal.source_provider, signal.source_external_id = "openaev", issue
        signal.evidence = {"resource_type": "finding", "finding_type": "text"}
        signal.dedupe_key = f"openaev:{issue}"
        signal.case_id = case.id if in_case else None
        signal.decision = decision or None
        session.add(signal)
        await session.commit()


async def _cases(world: _World) -> list[Any]:
    async with world.sessions() as session:
        found = await session.execute(select(CtemCase.id, CtemCase.state, CtemCase.updated_at))
        linked = await session.execute(select(CtemSignal.id, CtemSignal.case_id).order_by(CtemSignal.id))
        return [*found.all(), *linked.all()]


async def test_the_repair_drops_the_notes_and_keys_the_cves_twice_the_same(world: _World) -> None:
    for issue in ("note", "ended", "cve", "of-case", "accepted"):
        await world.store("SRV-1", issue)
    await _signal(world, "ended")
    await _signal(world, "of-case", in_case=True)
    await _signal(world, "accepted", reason_params={"entry_id": str(uuid.uuid4())})
    before, ids = await _cases(world), {r.external_id: r.id for r in await world.rows()}
    listed = [
        _listed(_raw("note", finding_type="text")),
        _listed(_raw("of-case", finding_type="text")),
        _listed(_raw("accepted", finding_type="text")),
        _listed(_raw("cve", finding_type="cve", value=CVE)),
    ]
    seen = []
    for _ in range(2):
        run = await world.check(*listed)
        assert run["error"] == ""
        rows = {r.external_id: r for r in await world.rows()}
        assert set(rows) == {"cve", "of-case", "accepted"}, "a note goes; what a case or an accepted risk holds stays"
        assert (rows["cve"].finding_key, rows["cve"].id, rows["cve"].state) == (CVE, ids["cve"], "open")
        assert {rows[i].state for i in ("of-case", "accepted")} == {"open"}
        seen.append({k: (r.finding_key, r.first_seen_at, r.last_seen_at, r.state) for k, r in rows.items()})
    assert seen[0] == seen[1] and await _cases(world) == before


async def test_a_finding_of_unread_class_stays(world: _World) -> None:
    await world.store("SRV-1", "f1")
    await world.check(_listed(_raw("f1", finding_type="")))
    assert [r.external_id for r in await world.rows()] == ["f1"]


async def test_one_cve_from_two_sources_meets_on_the_asset(world: _World) -> None:
    await world.check(_listed(_raw("f1", finding_type="cve", value=CVE)))
    async with world.sessions() as session:
        row = ef.FindingRow("SRV-1", CVE, "vulnerability", external_id="d1", severity="high")
        await ef.record(
            session,
            organization_id=world.org,
            provider="defender",
            source_kind="sync",
            integration_id=str(uuid.uuid4()),
            rows={"SRV-1": [row]},
        )
        await session.commit()
    assert {(r.source_provider, r.asset_key, r.finding_key) for r in await world.rows()} == {
        ("openaev", "SRV-1", CVE),
        ("defender", "SRV-1", CVE),
    }


async def test_a_source_reads_its_own_switch_and_its_own_last_read() -> None:
    async with (
        scratch_database("sourceownstate", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        ef.forget_intake()
        admin = User(id=uuid.uuid4(), email="a@example.test", full_name="A", hashed_password="x", role="admin")
        session.add_all([Organization(id=uuid.uuid4(), name="Org", role="primary"), admin])
        await session.flush()
        aev, edr = (
            Integration(id=uuid.uuid4(), provider=p, name=p, status="connected", user_id=admin.id)
            for p in ("openaev", "defender")
        )
        agent = Agent(id=uuid.uuid4(), name="Other", slug="other", user_id=admin.id)
        session.add_all([aev, edr, agent])
        await session.flush()
        held = {"status": "provisioned", "trigger_ids": {"finding_created": "t"}, "integration_id": str(aev.id)}
        session.add(
            Assignment(
                agent_id=agent.id,
                name="Listens to OpenAEV",
                prompt="p",
                trigger_type="integration_event",
                trigger_config={"provider": "openaev", STATE_KEY: held},
                enabled=True,
            )
        )
        intake = ExposureIntake(
            integration_id=edr.id,
            provider="defender",
            enabled=True,
            state={"last_run": ef.run_status("2026-12-30T04:00:00+00:00", error="HTTP 403: Vulnerability.Read.All")},
        )
        session.add(intake)
        await session.commit()

        bound = await sources.bound_sources(session, admin.id)
        pair = ("openaev", "listener")
        assert pair not in bound and pair in bound.not_set_up, "another assignment's trigger turns no source on"
        assert "Vulnerability.Read.All" in bound.read_errors["defender"][0]["reason"]
        assert bound.read_errors["defender"][0]["fix_route"] == "/integrations"

        reader = User(id=uuid.uuid4(), email="r@example.test", full_name="R", hashed_password="x", role="user")
        session.add(reader)
        await session.commit()
        connected = {"defender": {str(edr.id)}}
        hidden = (await sources.read_errors(session, reader.id, connected))["defender"][0]
        assert hidden["reason_code"] == "read_failed_untold"
        # The whole error text: a bare "403" also matches the digits of a timestamp or an id.
        assert "HTTP 403" not in str(hidden) and "Vulnerability.Read.All" not in str(hidden)
        edr.is_company_managed = True
        await session.commit()
        seen = (await sources.read_errors(session, reader.id, connected))["defender"][0]
        assert (seen["reason_code"], seen["fix_route"]) == ("read_failed_ask", "/ctem/signals")
        assert "Vulnerability.Read.All" in seen["reason"]

        row = CtemSignalSource(provider="openaev", kind="listener", integration_id=aev.id, enabled=False, state={})
        session.add(row)
        intake.state = {"last_run": ef.run_status("2026-12-30T05:00:00+00:00", read=3)}
        await session.commit()
        bound = await sources.bound_sources(session, admin.id)
        assert pair not in bound and pair in bound.off
        assert bound.read_errors == {}, "the next read that succeeds clears it"
