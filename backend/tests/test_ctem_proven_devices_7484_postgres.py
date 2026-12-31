# SPDX-License-Identifier: Apache-2.0

"""#7484 on PostgreSQL: a server a check proved exposed is a device of its case, on every read and at the close.

Three servers of one inventory, a case one OpenAEV signal opened about one of them, and a check that proved the port
open on the three, through the real ``record_signal``, ``record_validation`` and ``update_case``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.organization_asset import OrganizationAsset
from app.services.ctem.assets import case_devices
from app.services.ctem.cases import (
    case_asset_table,
    case_owner,
    cases_store,
    pass_coverage,
    proven_devices,
    undone_close,
)
from app.services.ctem.cases import validation_record as record
from app.services.ctem.cases.case_drift_declared import DECLARED_SINCE
from app.services.ctem.cases.signal_record import record_signal
from app.services.ctem.repairs import reopened_issue_backfill
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import acceptance_cover
from app.services.ctem.scoping.case_history import transition
from app.services.ctem.signals import signals
from app.services.ctem.ticketing import ticketing_targets
from tests import test_ctem_case_consistency_e2e_6338_postgres as estate
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = estate.NOW - timedelta(days=2)
HOUR = timedelta(hours=1)
SERVERS = ("srv-001", "srv-002", "srv-003")
PROVIDER_NAME = "ns1.example.net"


def _aev(host: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, host))


class World:
    def __init__(self, session: Any, org: uuid.UUID) -> None:
        self.session, self.org = session, org
        self.case_id: uuid.UUID | None = None

    async def open(self, name: str = "srv-001", *, member_open: bool = True, kind: str = "close_exposure") -> None:
        """The case of one OpenAEV signal, which gives srv-001 the name *name*."""
        row, created = await record_signal(
            self.session,
            organization_id=self.org,
            signal=signals.SignalInput(
                trigger_path="surface_drift",
                source_provider="openaev",
                source_external_id=_aev("srv-001"),
                subject_kind="asset",
                subject_ref=f"openaev asset {_aev('srv-001')}",
                lens="outside",
                observed_at=NOW,
                evidence={"event": "asset_created", "assets": [name], "hostnames": [name]},
                dedupe_key=f"surface_drift:openaev:{_aev('srv-001')}",
            ),
            recorded_via="listener",
            recorded_by="system",
            now=NOW,
        )
        assert created
        case = CtemCase(
            organization_id=self.org,
            vertical="cyber",
            title="Close the exposure of three servers",
            remediation_kind=kind,
            keys=[f"{kind}:asset/openaev asset {_aev('srv-001')}"],
            pinned_issues=[],
            fixed_versions={},
            state="validating",
            state_since=NOW,
            validations=[],
        )
        self.session.add(case)
        await self.session.flush()
        row.case_id, row.state = case.id, "case_opened"
        self.session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(row.id), open=member_open))
        await self.session.commit()
        self.case_id = case.id

    async def check(self, *hosts: str, result: str = "failed", at: datetime = NOW + HOUR, **over: Any) -> None:
        said: dict[str, Any] = {
            "provider": "openaev",
            "kind": "simulation",
            "result": result,
            "conclusive": True,
            "source_mode": "active",
            # A check that finds nothing left proves the fix, not the exposure.
            "evidence_type": "exposure" if result == "failed" else "remediation",
            "scope": "case_assets",
            "asset_count": len(hosts),
            "run_order": list(hosts),
        }
        await record.record_validation(self.session, await self.case(), **(said | over), ref=uuid.uuid4().hex, now=at)
        await self.session.commit()

    async def case(self) -> CtemCase:
        found: CtemCase | None = await self.session.get(CtemCase, self.case_id, populate_existing=True)
        assert found is not None
        return found

    async def state(self) -> str:
        return (await self.case()).state

    async def left(self) -> list[str]:
        entry = (await self.case()).validations[-1]
        return sorted((entry.get(pass_coverage.LEFT_OPEN) or {}).get("devices") or [])

    async def table(self) -> dict[str, Any]:
        case = await self.case()
        rendered, _signals = await case_asset_table.case_input(self.session, case)
        affected = await case_asset_table.affected_for_case(self.session, case, rendered)
        answer: dict[str, Any] = (await case_asset_table.read(self.session, case, affected))["asset_table"]
        return answer

    async def issue_open(self) -> bool:
        query = select(CtemCaseIssue.open).where(CtemCaseIssue.case_id == self.case_id)
        return bool((await self.session.execute(query)).scalar_one())

    async def declared(self, *, evidence: str = DECLARED_SINCE, issue_at: datetime = NOW + 2 * HOUR) -> None:
        """The case and its issue closed by a sweep that found the host declared."""
        case = await self.case()
        issue = (await self.session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalar_one()
        issue.open = False
        self.session.add(
            case_events.case_event(
                case.id, "system", "issue_closed", issue_at, issue=f"signal:{issue.external_id}", evidence=evidence
            )
        )
        self.session.add(transition(case, "resolved", NOW + 2 * HOUR, evidence=evidence, actor="system"))
        case.resolution_kind = "not_relevant"
        await self.session.commit()


@pytest.fixture
async def world() -> AsyncIterator[World]:
    async with (
        scratch_database("ctemproven7484", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        hosts = [{**estate._host(h), "source": "openaev", "external_id": _aev(h)} for h in (*SERVERS, "other-1")]
        yield World(session, await estate._org(session, hosts))


def _on_case(answer: dict[str, Any]) -> list[str]:
    return sorted(r["name"] for r in answer["rows"] if r["on_case"])


# ── the close ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["srv-001", PROVIDER_NAME])
@pytest.mark.parametrize("member_open", [True, False])
async def test_a_pass_on_one_server_leaves_the_case_open_for_the_others(
    world: World, name: str, member_open: bool
) -> None:
    await world.open(name, member_open=member_open)
    await world.check(*SERVERS)
    await world.check("srv-001", result="not_exposed", at=NOW + 2 * HOUR)
    assert await world.state() != "resolved" and await world.left() == ["srv-002", "srv-003"]
    await world.check(*SERVERS, result="not_exposed", at=NOW + 3 * HOUR)
    assert await world.state() == "resolved" and await world.left() == []


async def test_two_passes_close_the_case_together(world: World) -> None:
    await world.open()
    await world.check(*SERVERS)
    await world.check("srv-001", "srv-002", result="not_exposed", at=NOW + 2 * HOUR)
    assert await world.state() != "resolved" and await world.left() == ["srv-003"]
    await world.check("srv-003", result="not_exposed", at=NOW + 3 * HOUR)
    assert await world.state() == "resolved"


async def test_a_server_that_fails_again_after_its_pass_is_left(world: World) -> None:
    await world.open()
    await world.check(*SERVERS)
    await world.check("srv-002", result="not_exposed", at=NOW + 2 * HOUR)
    await world.check("srv-002", at=NOW + 3 * HOUR)
    await world.check("srv-001", "srv-003", result="not_exposed", at=NOW + 4 * HOUR)
    assert await world.state() != "resolved" and await world.left() == ["srv-002"]


# ── the reads ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["srv-001", PROVIDER_NAME])
async def test_every_read_gives_the_same_three_servers(world: World, name: str) -> None:
    await world.open(name)
    await world.check(*SERVERS)
    answer, case = await world.table(), await world.case()
    rows = {r["name"]: r for r in answer["rows"]}
    # A device its source names by id keeps the name its signal gives (#6688); the inventory's is an alias.
    shown = sorted({name, "srv-002", "srv-003"})
    assert _on_case(answer) == shown == sorted(rows), "none is beside the case"
    assert {r["state"] for r in rows.values()} == {"exposed"} and all(r["asset_id"] for r in rows.values())
    assert len({r["asset_id"] for r in rows.values()}) == 3
    assert {name, *rows[name]["aliases"]} >= {name, "srv-001"}
    devices = await case_devices.case_devices(world.session, case)
    assert devices.count() == devices.open_count() == answer["total"] == 3
    facts = ticketing_targets.listed(await ticketing_targets.case_asset_facts(world.session, case))
    assert sorted(f.name for f in facts) == shown
    names, _pinned = await case_owner._routing_names(
        world.session, case, await case_owner._asset_signals(world.session, case.id)
    )
    assert len(names) == 3
    proven = await proven_devices.of_case(world.session, case) or []
    offer, _held = await acceptance_cover.offer_of(world.session, case, proven=proven, now=NOW + 2 * HOUR)
    assert len(offer["items"]) == 3, "the card names each server once"


async def test_the_total_does_not_drop_as_servers_are_fixed(world: World) -> None:
    await world.open()
    await world.check(*SERVERS)
    await world.check("srv-002", result="not_exposed", at=NOW + 2 * HOUR)
    answer = await world.table()
    assert _on_case(answer) == sorted(SERVERS)
    assert {r["name"]: r["state"] for r in answer["rows"]}["srv-002"] == "not_exposed"
    devices = await case_devices.case_devices(world.session, await world.case())
    assert (devices.count(), devices.open_count()) == (3, 2)


@pytest.mark.parametrize("said", [{"result": "not_exposed"}, {"result": "failed", "conclusive": False}])
async def test_a_host_no_check_proved_exposed_is_not_added(world: World, said: dict[str, Any]) -> None:
    await world.open()
    await world.check("srv-001")
    await world.check("other-1", at=NOW + 2 * HOUR, **said)
    assert _on_case(await world.table()) == ["srv-001"]
    assert (await case_devices.case_devices(world.session, await world.case())).count() == 1


async def test_two_assets_of_one_name_are_two_devices(world: World) -> None:
    await world.open()
    query = select(OrganizationAsset.id, OrganizationAsset.name).where(OrganizationAsset.name.in_(SERVERS))
    ids = {name: str(asset_id) for asset_id, name in (await world.session.execute(query)).all()}
    case = await world.case()
    case.validations = [
        {
            "result": "failed",
            "conclusive": True,
            "evidence_type": "exposure",
            "source_mode": "active",
            "provider": "openaev",
            "at": (NOW + HOUR).isoformat(),
            "scope": "case_assets",
            "assets": [{"asset_id": ids[h], "name": "twin", "matched": "twin"} for h in ("srv-002", "srv-003")],
        }
    ]
    await world.session.commit()
    assert (await case_devices.case_devices(world.session, await world.case())).count() == 3
    assert (await world.table())["total"] == 3


async def test_a_patch_case_reads_no_device_from_its_checks(world: World) -> None:
    await world.open(kind="patch")
    await world.check(*SERVERS)
    assert _on_case(await world.table()) == ["srv-001"]
    assert (await case_devices.case_devices(world.session, await world.case())).proven == ()


# ── the reopening ───────────────────────────────────────────────────────


@pytest.mark.parametrize("by", ["user", "agent", "check"])
async def test_a_reopened_case_has_its_issue_open_again(world: World, by: str) -> None:
    await world.open()
    await world.check(*SERVERS)
    await world.declared()
    assert not await world.issue_open()
    if by == "check":
        await world.check(*SERVERS, at=NOW + 3 * HOUR)
    else:
        await cases_store.update_case(
            world.session,
            await world.case(),
            actor=str(uuid.uuid4()),
            actor_kind=by,
            state="analyzing",
            reason="still exposed",
            now=NOW + 3 * HOUR,
        )
        await world.session.commit()
    assert await world.state() not in ("resolved", "accepted_risk") and await world.issue_open()
    query = select(CtemCaseEvent.reason).where(CtemCaseEvent.kind == "issue_reopened")
    assert (await world.session.execute(query)).scalars().all() == [undone_close.REOPENED]


async def test_an_issue_closed_before_the_close_stays_closed(world: World) -> None:
    await world.open()
    await world.check(*SERVERS)
    await world.declared(issue_at=NOW + HOUR)
    await world.check(*SERVERS, at=NOW + 3 * HOUR)
    assert await world.state() != "resolved" and not await world.issue_open()


# ── the repair ──────────────────────────────────────────────────────────


async def _reopened_before(world: World) -> None:
    """The case as a build before #7484 reopened it: its state moved, its issue left closed."""
    await world.open()
    await world.check(*SERVERS)
    await world.declared()
    case = await world.case()
    world.session.add(transition(case, "analyzing", NOW + 3 * HOUR, reason="still exposed", actor="user-1"))
    await world.session.commit()


async def _repair(world: World) -> int:
    written = 0
    for case_id in await reopened_issue_backfill.candidates(world.session):
        case = await world.session.get(CtemCase, case_id)
        written += await reopened_issue_backfill.reopen_case_issues(world.session, case, now=NOW + 4 * HOUR)
    await world.session.commit()
    return written


async def test_the_repair_opens_the_issue_once_and_moves_no_case(world: World) -> None:
    await _reopened_before(world)
    before = len((await world.session.execute(select(CtemCaseEvent.id))).all())
    assert await _repair(world) == 1 and await world.issue_open() and await world.state() == "analyzing"
    assert len((await world.session.execute(select(CtemCaseEvent.id))).all()) == before + 1
    assert await _repair(world) == 0


async def test_the_repair_leaves_a_case_every_server_of_which_passed(world: World) -> None:
    await _reopened_before(world)
    case = await world.case()
    case.validations = [
        *case.validations,
        {**case.validations[-1], "ref": "later", "result": "not_exposed", "at": (NOW + 4 * HOUR).isoformat()},
    ]
    await world.session.commit()
    assert await _repair(world) == 0 and not await world.issue_open()
