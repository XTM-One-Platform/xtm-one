# SPDX-License-Identifier: Apache-2.0

"""#6682 on PostgreSQL: the title of a coverage case gives the devices of its open members, as its page does.

A coverage title counted one device per signal and named the case's own cause for every member: a server with
three blind spots read as three devices "no sensor reports on". The inventory, the signals, the daily pass and
the case page are the real ones here.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import Response
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.assets import identifier_index
from app.services.ctem.cases import (
    case_open,
    case_publish,
    case_rescope_run,
    coverage_cases,
    coverage_titles,
    sensor_pass,
)
from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
from app.services.ctem.cases.patch_case_title import set_case_title
from app.services.ctem.scoping import pending_events
from app.services.inventory import asset_store
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_case_host_join_6596_postgres import _alone, _inventory  # noqa: F401 - _alone is a fixture

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
#: An asset id the inventory no longer holds: it was merged into another.
MERGED_AWAY = "6f1c2d3e-0000-4000-8000-0000000000aa"


@dataclass
class World:
    """One organization, its inventory and one open coverage case."""

    sessions: Any
    org: uuid.UUID
    admin: uuid.UUID
    case: uuid.UUID
    assets: dict[str, str] = field(default_factory=dict)

    async def join(
        self,
        host: str,
        cause: str = "no_sensor",
        *,
        asset: str = MERGED_AWAY,
        day: int = 0,
        opened: bool = True,
        on: uuid.UUID | None = None,
    ) -> str:
        """A signal on *host* as its source records it, a member of the case; its id."""
        signal = _signal(self.org, host, cause, asset=asset, day=day)
        async with self.sessions() as session:
            signal.case_id = on or self.case
            session.add(signal)
            session.add(CtemCaseIssue(case_id=signal.case_id, source="signal", external_id=str(signal.id), open=opened))
            await session.commit()
        return str(signal.id)

    async def set_open(self, signal_id: str, value: bool) -> None:
        async with self.sessions() as session:
            query = select(CtemCaseIssue).where(CtemCaseIssue.external_id == signal_id)
            (await session.execute(query)).scalar_one().open = value
            await session.commit()

    async def daily_pass(self) -> dict[str, Any]:
        """The end of the daily inventory evaluation: no signal is recorded."""
        async with self.sessions() as session:
            return await ctem_inventory_staleness._coverage_passes(
                session, organization_id=self.org, profile=None, stale_days=30, at=NOW
            )

    async def title(self) -> str:
        """The title, its number checked equal to the ``open_asset_count`` of the case page."""
        async with self.sessions() as session:
            user = await session.get(User, self.admin)
            page: dict[str, Any] = await api.get_ctem_case(self.case, Response(), session, user)
        title = str(page["title"])
        if " on " in title:
            assert int(title.rsplit(" on ", 1)[1].split()[0]) == page["open_asset_count"]
        return title

    async def stored(self) -> CtemCase:
        async with self.sessions() as session:
            case = await session.get(CtemCase, self.case)
            assert case is not None
            return case

    async def open_members(self) -> set[str]:
        async with self.sessions() as session:
            rows = await session.execute(
                select(CtemCaseIssue.external_id).where(
                    CtemCaseIssue.case_id == self.case, CtemCaseIssue.open.is_(True)
                )
            )
            return set(rows.scalars())

    async def events(self, kind: str) -> list[CtemCaseEvent]:
        async with self.sessions() as session:
            query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == self.case, CtemCaseEvent.kind == kind)
            return list((await session.execute(query.order_by(CtemCaseEvent.at))).scalars())


def _signal(org: uuid.UUID, host: str, cause: str, *, asset: str, day: int = 0) -> CtemSignal:
    seen = NOW - timedelta(days=30 - day)
    if cause in ("version_unknown", "never_measured"):
        path = "blind_spot" if cause == "version_unknown" else "control_decay"
        provider = "opencrq"
        key = f"{path}:opencrq:asset:{asset}:{cause}:{seen.isoformat()}"
        evidence: dict[str, Any] = {"event": "gap", "state": cause, "opencrq_asset_ids": [asset]}
    else:
        path, provider, key = "blind_spot", "xtm_one", f"blind_spot:xtm_one:{cause}:asset:{asset}"
        evidence = {"event": "sensor_coverage_gap", "detail": cause}
    return CtemSignal(
        id=uuid.uuid4(),
        organization_id=org,
        trigger_path=path,
        lens="inside",
        source_provider=provider,
        subject_kind="asset",
        subject_ref=host,
        subject_label=host,
        # Two signals raised on ids that are gone keep two keys.
        dedupe_key=key if asset != MERGED_AWAY else key.replace(MERGED_AWAY, str(uuid.uuid4())),
        evidence=evidence,
        state="case_opened",
        decision={"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 720, "scope": {}},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=seen,
        last_seen_at=seen,
        observed_at=seen,
        seen_count=1,
    )


def _case(org: uuid.UUID, title: str, key: str = "restore_coverage:cause/xtm_one/no_sensor") -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=org,
        vertical="cyber",
        title=title,
        remediation_kind="restore_coverage",
        keys=[key],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        trigger_path="blind_spot",
        risk_scenario_ids=[],
        severity="P3",
        tickets=[],
        fixed_versions={},
        validations=[],
        validation_plan=False,
        created_at=NOW,
    )


@pytest.fixture(autouse=True)
def _pass_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The daily pass with nothing new to record or re-scope."""

    async def nothing(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def quiet(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(sensor_pass, "evaluate", nothing)
    monkeypatch.setattr(case_rescope_run, "daily_blind_spot_pass", nothing)
    monkeypatch.setattr(case_publish, "publish_pending", quiet)


@asynccontextmanager
async def _world(title: str, hosts: dict[str, tuple[str, str]]) -> AsyncIterator[World]:
    async with scratch_database("ctemcoveragetitle6682", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
            admin = User(
                id=uuid.uuid4(),
                email=f"admin-{uuid.uuid4().hex[:8]}@test.local",
                full_name="Admin",
                hashed_password="x",
                role="admin",
            )
            session.add_all([org, admin])
            await session.flush()
            await _inventory(session, org.id, admin.id, hosts)
            case = _case(org.id, title)
            session.add(case)
            await session.flush()
            rows = await session.execute(select(OrganizationAsset.canonical_key, OrganizationAsset.id))
            assets = {key: str(asset_id) for key, asset_id in rows.all()}
            session.add(
                WorkItem(
                    title=f"Remediation decision: {title}",
                    correlation_key=f"ctem:remediation:{case.id}",
                    status="open",
                    needs_human=True,
                )
            )
            world = World(db.sessions, org.id, admin.id, case.id, assets)
            await session.commit()
        yield world


async def _card(world: World) -> str:
    async with world.sessions() as session:
        return str((await session.execute(select(WorkItem.title))).scalar_one())


EDR = "Restore EDR coverage: no sensor reports on"
SERVER = {"srv": ("srv-1", "srv-1.corp.example")}


async def test_one_server_with_three_causes_counts_once_and_keeps_its_members() -> None:
    async with _world(f"{EDR} 3 devices", SERVER) as world:
        members = {
            await world.join("srv-1", "no_sensor", asset=world.assets["srv"]),
            await world.join("srv-1.corp.example", "sensor_silent", asset=world.assets["srv"], day=1),
            await world.join("srv-1", "never_measured", asset="sa-1", day=2),
        }
        await world.daily_pass()
        assert await world.title() == "Restore coverage on 1 device"
        assert await world.open_members() == members
        assert await _card(world) == "Remediation decision: Restore coverage on 1 device"
        (event,) = await world.events("title")
        assert (event.actor, event.from_value, event.to_value) == (
            "system",
            f"{EDR} 3 devices",
            "Restore coverage on 1 device",
        )
        # A second pass writes nothing.
        before = await world.stored()
        await world.daily_pass()
        assert len(await world.events("title")) == 1 and await world.events("issue_closed") == []
        assert (await world.stored()).updated_at == before.updated_at


async def test_two_sensor_signals_of_one_asset_say_one_device() -> None:
    """Raised under two ids, one of them merged away since: the earlier reading closes."""
    async with _world(f"{EDR} 2 devices", SERVER) as world:
        earlier = await world.join("srv-1.corp.example")
        newer = await world.join("srv-1", asset=world.assets["srv"], day=1)
        await world.daily_pass()
        assert await world.title() == f"{EDR} 1 device"
        assert await world.open_members() == {newer}
        (closed,) = await world.events("issue_closed")
        assert closed.issue == f"signal:{earlier}"


async def test_two_assets_the_inventory_holds_are_never_one_device_for_a_closure() -> None:
    """A renamed asset: both signals now read the name of one asset, each was raised on its own."""
    async with _world(f"{EDR} 9 devices", {**SERVER, "old": ("srv-0", "srv-0")}) as world:
        members = {
            await world.join("srv-1", asset=world.assets["srv"]),
            await world.join("srv-1", asset=world.assets["old"], day=1),
        }
        await world.daily_pass()
        assert await world.open_members() == members
        # The list shows one row, so the title says one device.
        assert await world.title() == f"{EDR} 1 device"


async def test_an_ambiguous_name_counts_once_and_never_closes_a_member() -> None:
    hosts = {"a": ("laptop", "l-1"), "b": ("laptop", "l-2"), **SERVER}
    async with _world(f"{EDR} 6 devices", hosts) as world:
        members = {await world.join("laptop", day=n) for n in range(5)}
        members.add(await world.join("srv-1", asset=world.assets["srv"]))
        await world.daily_pass()
        assert await world.open_members() == members
        assert await world.title() == f"{EDR} 2 devices"


async def test_several_causes_name_none_and_a_closed_member_counts_no_more() -> None:
    """The case C of the issue in small: two causes, a device closed at source, then one cause left, then two."""
    async with _world("Restore OpenCRQ coverage: OS version unreadable on 5 devices", SERVER) as world:
        await world.join("mac-1", "version_unknown", asset="sa-1")
        await world.join("mac-2", "version_unknown", asset="sa-2")
        await world.join("mac-3", "version_unknown", asset="sa-3", opened=False)
        silent = await world.join("srv-1", "sensor_silent", asset=world.assets["srv"])
        await world.daily_pass()
        assert await world.title() == "Restore coverage on 3 devices"
        await world.set_open(silent, False)
        await world.daily_pass()
        assert await world.title() == "Restore OpenCRQ coverage: OS version unreadable on 2 devices"
        await world.set_open(silent, True)
        await world.daily_pass()
        assert await world.title() == "Restore coverage on 3 devices"
        assert len(await world.events("title")) == 3


@pytest.mark.parametrize("broken", ["identifier_index", "assets_by_reference"])
async def test_an_unreadable_inventory_changes_neither_title_nor_cards(
    monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    async with _world(f"{EDR} 2 devices", SERVER) as world:
        members = {
            await world.join("srv-1.corp.example"),
            await world.join("srv-1", asset=world.assets["srv"], day=1),
            await world.join("host-9", day=1),
        }

        async def unreadable(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("the inventory does not answer")

        with monkeypatch.context() as patched:
            patched.setattr(asset_store, broken, unreadable)
            identifier_index._identifier_memo.clear()
            # Counted by name, the case would say 3.
            assert (await world.daily_pass())["coverage_cases"] == {"replaced": 0}
            assert (await world.stored()).title == f"{EDR} 2 devices"
            assert await _card(world) == f"Remediation decision: {EDR} 2 devices"
            assert await world.open_members() == members
        identifier_index._identifier_memo.clear()
        await world.daily_pass()
        assert await world.title() == f"{EDR} 2 devices"
        assert await world.events("title") == []


async def test_a_title_someone_set_is_kept_by_a_join_and_by_the_pass() -> None:
    async with _world(f"{EDR} 1 device", SERVER) as world:
        await world.join("host-1")
        async with world.sessions() as session:
            case = await session.get(CtemCase, world.case)
            await set_case_title(session, case, "Enrol the lab servers", actor="agent", reason=None, now=NOW)
            joining = _signal(world.org, "host-2", "no_sensor", asset=MERGED_AWAY, day=3)
            joining.state = "confirmed"
            session.add(joining)
            await session.flush()
            joined = await case_open.open_from_signal(
                session, joining, events=pending_events.PendingEvents(), now=NOW
            )
            assert joined is not None and joined.id == world.case
            await session.commit()
        await world.daily_pass()
        assert await world.title() == "Enrol the lab servers"
        assert len(await world.open_members()) == 2
        assert [e.actor for e in await world.events("title")] == ["agent"]


@pytest.mark.parametrize("named", [False, True])
async def test_a_case_that_becomes_the_roll_up_loses_its_device_title_only(named: bool) -> None:
    async with _world("Restore coverage of host-1", SERVER) as world:
        await world.join("host-1")
        async with world.sessions() as session:
            case = await session.get(CtemCase, world.case)
            assert case is not None
            case.keys = ["restore_coverage:asset/host-1"]
            if named:
                await set_case_title(session, case, "Enrol the lab servers", actor="agent", reason=None, now=NOW)
            other = _case(world.org, "Restore coverage of host-2", "restore_coverage:asset/host-2")
            other.created_at = NOW + timedelta(hours=1)
            session.add(other)
            await session.commit()
        await world.join("host-2", on=other.id)
        async with world.sessions() as session:
            assert await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW) == 1
            await session.commit()
        assert await world.title() == ("Enrol the lab servers" if named else f"{EDR} 2 devices")


def test_only_the_words_of_the_platform_are_a_coverage_title() -> None:
    cause = ("xtm_one", "no_sensor")
    for title in (
        f"{EDR} 730 devices",
        f"{EDR} 1 device",
        "Restore EDR coverage: sensor silent on 35 devices",
        "Restore OpenCRQ coverage: no source reports on 2 assets",
        "Restore coverage on 27 devices",
        "Restore coverage on 1 device",
    ):
        assert coverage_titles.is_coverage_title(title, cause), title
    for title in (
        "Restore coverage of host-1",
        "Enrol the lab servers on 12 devices",
        "Restore coverage on 1 devices",
        f"{EDR} 730 devices in Paris",
        "",
        None,
    ):
        assert not coverage_titles.is_coverage_title(title, cause), title
