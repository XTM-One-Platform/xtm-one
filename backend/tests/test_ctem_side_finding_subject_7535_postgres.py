# SPDX-License-Identifier: Apache-2.0

"""#7535 on PostgreSQL: a side finding held for its subject is decided again on the same signal once it names the asset.

Through :func:`side_finding_record.record`, the real scope gate and the real case opening: only the organization's
profile, its inventory index and the remote reads are given. And the rule reaches a platform already seeded.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.agents import seed
from app.agents.builtin_agents import CTEM_SIDE_FINDING_COVERAGE_RULE
from app.models.assignment import Assignment
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.cases import side_finding_record
from app.services.ctem.scoping import opening_pause
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
HOST = "host-1"
SERVERS = "Payments"
SENTENCE = "Agent token readable in events of host-1"


@pytest.fixture
def _world(monkeypatch: pytest.MonkeyPatch) -> None:
    async def profile(_db: Any, _org: Any) -> Any:
        return oc.parse_profile(
            {
                "assets_exposure": [{"name": HOST, "category": "host"}],
                "primary_assets": [{"name": SERVERS, "criticality": "critical"}],
                "prioritization_policy": {"min_primary_asset_criticality": "medium"},
            }
        )

    async def index(*_a: Any, **_k: Any) -> pa.PrimaryAssetIndex:
        reacher = pa.Reacher(name=HOST, keys={HOST}, products={}, os_family="")
        reacher.links.append((pa.Link(pa.primary_asset_key(SERVERS), "rule", ("used_by",)), "asset", HOST))
        return pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])

    async def scenarios(*_a: Any, **_k: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def opening(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(store, "_profile", profile)
    monkeypatch.setattr(store, "_primary_assets", index)
    monkeypatch.setattr(store, "_scenarios_for", scenarios)
    monkeypatch.setattr(store, "default_scenario_reader", nothing)
    monkeypatch.setattr(store, "_drop_inventory_held", nothing)
    monkeypatch.setattr(opening_pause, "is_on", opening)


async def _source_case(session: Any) -> CtemCase:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    case = CtemCase(
        organization_id=org.id, title="Patch", remediation_kind="patch", keys=["patch:asset/other"], state="new"
    )
    session.add(case)
    await session.flush()
    return case


async def _write(session: Any, case: CtemCase, *, at: datetime, **evidence: Any) -> dict[str, Any]:
    """One ``side_findings`` item written by an agent's tool; the outcome the write answers."""
    item = {
        "subject": SENTENCE,
        "subject_kind": "asset",
        "trigger_path": "credential_leak",
        "evidence": {"title": "Agent token readable in process events", "severity": "high", **evidence},
    }
    (finding,) = side.parse([item])
    report: list[dict[str, Any]] = []
    await side_finding_record.record(session, case, finding, actor="agent", now=at, recorded_via="tool", report=report)
    await session.flush()
    return report[0]


async def _signals(session: Any) -> list[CtemSignal]:
    return list((await session.execute(select(CtemSignal).execution_options(populate_existing=True))).scalars())


@pytest.mark.usefixtures("_world")
@pytest.mark.parametrize("named", [{"assets": [HOST]}, {"primary_assets": [SERVERS]}])
async def test_recorded_again_with_its_asset_the_same_signal_gets_one_case(named: dict[str, Any]) -> None:
    async with (
        scratch_database("ctemsidesubject", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        source = await _source_case(session)
        held = await _write(session, source, at=NOW)
        assert (held["state"], held["reason_code"]) == ("to_validate", "subject_unresolved")
        assert "evidence.assets" in held["next"] and "evidence.primary_assets" in held["next"]
        assert "case_id" not in held

        again = await _write(session, source, at=NOW + timedelta(hours=1), **named)
        (row,) = await _signals(session)
        assert again["signal"] == held["signal"] and row.seen_count == 2
        assert again["state"] == row.state == "case_opened" and "next" not in again
        opened = (await session.execute(select(CtemCase).where(CtemCase.id != source.id))).scalars().all()
        assert [str(case.id) for case in opened] == [again["case_id"]] == [str(row.case_id)]


@pytest.mark.usefixtures("_world")
async def test_recorded_again_with_a_name_the_inventory_lacks_it_stays_held_and_says_so() -> None:
    async with (
        scratch_database("ctemsidesubject", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        source = await _source_case(session)
        held = await _write(session, source, at=NOW)
        again = await _write(session, source, at=NOW + timedelta(hours=1), assets=["host-9"])
        assert again["signal"] == held["signal"] and again["state"] == "to_validate"
        assert 'Not in the inventory: "host-9".' in again["next"]


async def test_a_platform_already_seeded_gets_the_new_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    shipped = [a for a in seed._seeded_builtin_agents() if a["slug"] == "ctem-threat-response-orchestrator"]
    monkeypatch.setattr(seed, "_seeded_builtin_agents", lambda: [dict(a) for a in shipped])

    async def boot(sessions: Any) -> None:
        async with sessions() as session:
            await seed.seed_builtin_agents(session, platform_mode="xtm_one")
            await seed.seed_builtin_assignments(session, platform_mode="xtm_one")
            await session.commit()

    async with scratch_database("sidesubjectrule", tables=ALL_TABLES, extensions=("vector",)) as db:
        await boot(db.sessions)
        async with db.sessions() as session:
            holding = Assignment.prompt.contains(CTEM_SIDE_FINDING_COVERAGE_RULE, autoescape=True)
            rows = list((await session.execute(select(Assignment).where(holding))).scalars())
            ids = {row.id for row in rows}
            assert ids
            for row in rows:
                row.prompt = "the prompt of the former release"
            await session.commit()
        await boot(db.sessions)
        async with db.sessions() as session:
            assert set((await session.execute(select(Assignment.id).where(holding))).scalars()) == ids
