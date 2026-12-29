# SPDX-License-Identifier: Apache-2.0

"""#6862 on PostgreSQL: a product not seen ends an accepted risk only when a source listed it there before.

The inventory is written by its own code: source records, the software each source read, then the rebuild.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAssetSbom
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.user import User
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.reporting import cases_view as view
from app.services.ctem.risks import accepted_presence as presence
from app.services.ctem.scoping.acceptance_fill import fill_cases
from app.services.inventory import asset_records, asset_store
from tests import test_ctem_unaffected_close_hold_6661_postgres as base

pytestmark = pytest.mark.integration

NOW = base.NOW
ACCEPTED = NOW - timedelta(days=3)
HOST = "srv-1"
Software = tuple[str, str, str]
LIBRARY: Software = ("Acme", "Widget Library", "5.3.13")
SHELL: Software = ("gnu", "bash", "5.2")
OTHER_SOURCE = "tanium"


def _at(days: float) -> datetime:
    return NOW + timedelta(days=days)


class _World:
    """One accepted patch case on one device, whose inventory the sources write."""

    def __init__(self, session: Any, org_id: uuid.UUID) -> None:
        self.session, self.org = session, org_id
        self.case: CtemCase

    async def read(
        self,
        days: float,
        *software: Software,
        source: str = "defender",
        ref: str = "d-1",
        listed: bool = True,
        unread: bool = False,
        contact: float | None = None,
    ) -> None:
        """One sync of *source*, *days* from now: the device it returns (*listed*) and the software it read there."""
        rows = [
            {
                "name": HOST, "source": source, "external_id": ref, "sync_id": f"sync-{source}", "category": "host",
                "last_seen": _at(days if contact is None else contact).isoformat(),
            }
        ]  # fmt: skip
        if listed:
            await asset_records.upsert_records(self.session, self.org, rows, origin=f"sync:{source}", actor="system")
        entries = [{"vendor": v, "product": p, "version": version} for v, p, version in software]
        read = {ref: entries} if listed and not unread else {}
        before = {d.id: list(d.components) for d in await self._documents()}
        await asset_store.replace_endpoint_software(
            self.session, self.org, source, read, complete=True, unread=[ref] if unread else []
        )
        for doc in await self._documents():
            if before.get(doc.id) != list(doc.components):
                await self.session.execute(
                    update(OrganizationAssetSbom)
                    .where(OrganizationAssetSbom.id == doc.id)
                    .values(imported_at=_at(days))
                )
                await self.session.refresh(doc)
        await asset_records.rebuild_from_records(self.session, self.org)
        await self.session.commit()

    async def _documents(self) -> list[OrganizationAssetSbom]:
        return list((await self.session.execute(select(OrganizationAssetSbom))).scalars())

    async def remove(self, source: str) -> None:
        """An administrator removes *source* and what it brought."""
        for model, column in ((OrganizationAssetSbom, "anchor_source"), (OrganizationAssetRecord, "source")):
            for row in (await self.session.execute(select(model).where(getattr(model, column) == source))).scalars():
                await self.session.delete(row)
        await self.session.flush()
        await asset_records.rebuild_from_records(self.session, self.org)
        await self.session.commit()

    async def accept(self, *, evidence: dict[str, Any] | None = None, seen: float = -5, **over: Any) -> None:
        """Accept the risk; the signal carries *evidence*, last reported *seen* days from now."""
        owner = User(email=f"{uuid.uuid4().hex}@example.com", full_name="Owner")
        self.session.add(owner)
        await self.session.flush()
        values = {
            "product_label": "Widget Library", "fixed_versions": {"Widget Library": "5.3.18"}, "state": "accepted_risk",
            "state_since": ACCEPTED, "accepted_until": _at(60), "accepted_reason": "later", "owner_user_id": owner.id,
        }  # fmt: skip
        self.case = await base._case(self.session, self.org, HOST, **{**values, **over})
        signal = (await self.session.execute(select(CtemSignal))).scalar_one()
        signal.evidence = {**signal.evidence, **(evidence or {})}
        signal.observed_at = signal.last_seen_at = _at(seen)
        await fill_cases(self.session, now=NOW)
        await self.session.commit()

    async def sweep(self, days: float) -> bool:
        """One sweep; whether the case resolved, its accepted risk ended as fixed with it."""
        done = await base._settle(self.session, self.case, _at(days))
        entry = (await self.session.execute(select(CtemAcceptedRisk))).scalar_one()
        assert (self.case.state, entry.ended_at is not None) == (
            ("resolved", True) if done else ("accepted_risk", False)
        )
        return done

    async def events(self, kind: str) -> list[CtemCaseEvent]:
        query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == self.case.id, CtemCaseEvent.kind == kind)
        return list((await self.session.execute(query.order_by(CtemCaseEvent.at))).scalars())


@pytest.fixture
async def world() -> AsyncIterator[_World]:
    async with base._database() as sessions, sessions() as session:
        org_id = await base._org(session)
        yield _World(session, org_id)


async def test_a_product_the_inventory_never_listed_keeps_the_acceptance(world: _World) -> None:
    await world.read(-4, SHELL)
    await world.accept()
    await world.read(-1, SHELL, ("gnu", "tar", "1.35"))
    assert not await world.sweep(0)
    await world.read(1, SHELL)
    assert not await world.sweep(1.1)
    assert await world.events(presence.KIND) == []


async def test_an_open_case_closes_on_the_same_absence_as_before(world: _World) -> None:
    await world.read(-1, SHELL)
    await world.accept(state="waiting_decision", accepted_until=None, accepted_reason=None)
    assert await base._settle(world.session, world.case, NOW)
    assert world.case.resolution_kind == close.RESOLUTION


async def test_a_product_listed_then_gone_from_the_same_source_ends_it(world: _World) -> None:
    await world.read(-4, SHELL, LIBRARY)
    await world.accept()
    assert not await world.sweep(-2)
    [listed] = await presence.recorded(world.session, world.case.id)
    assert (listed.source, listed.external_id, listed.product, listed.version, listed.at) == (
        "defender", "d-1", "Widget Library", "5.3.13", _at(-2),
    )  # fmt: skip
    # Read again unchanged, the presence is not written twice.
    assert not await world.sweep(-1.5) and len(await world.events(presence.KIND)) == 1

    await world.read(-1, SHELL)
    assert await world.sweep(0)
    closed = (await world.events("state"))[-1]
    said = "Widget Library 5.3.13 listed by defender on 2026-12-23, gone from its read of 2026-12-24"
    assert said in str(closed.evidence)
    history = view._served_history(await world.events(presence.KIND))
    assert history == []
    # A second pass finds nothing to do.
    assert await close.close_unaffected_patch_cases(world.session, now=_at(1)) == 0


async def test_a_product_listed_only_after_the_acceptance_counts(world: _World) -> None:
    await world.read(-4, SHELL)
    await world.accept()
    assert not await world.sweep(-2)
    await world.read(-1.5, SHELL, LIBRARY)
    assert not await world.sweep(-1.4)
    await world.read(-1, SHELL)
    assert await world.sweep(0)


async def test_an_accepted_case_with_no_recorded_presence_stays(world: _World) -> None:
    """Gone before the first sweep that could record it: what an earlier build accepted has no proof."""
    await world.read(-4, SHELL, LIBRARY)
    await world.accept()
    await world.read(-1, SHELL)
    assert not await world.sweep(0)


async def _listed(world: _World) -> None:
    await world.read(-4, SHELL, LIBRARY)
    await world.accept()
    assert not await world.sweep(-2)


async def test_the_source_that_listed_it_is_removed(world: _World) -> None:
    await _listed(world)
    await world.read(-1, SHELL, source=OTHER_SOURCE, ref="t-1")
    await world.remove("defender")
    assert not await world.sweep(0)


async def test_the_source_no_longer_returns_the_device(world: _World) -> None:
    await world.read(-4, SHELL, source=OTHER_SOURCE, ref="t-1")
    await _listed(world)
    await world.read(-1, listed=False)
    await world.read(-1, SHELL, ("gnu", "tar", "1.35"), source=OTHER_SOURCE, ref="t-1")
    assert not await world.sweep(0)


async def test_a_software_read_that_failed_changes_nothing(world: _World) -> None:
    await _listed(world)
    await world.read(-1, unread=True)
    assert not await world.sweep(0)


async def test_an_empty_list_proves_nothing(world: _World) -> None:
    await world.read(-4, SHELL, source=OTHER_SOURCE, ref="t-1")
    await _listed(world)
    await world.read(-1)
    await world.read(-1, SHELL, ("gnu", "tar", "1.35"), source=OTHER_SOURCE, ref="t-1")
    assert not await world.sweep(0)


async def test_a_list_that_reached_the_cap_proves_nothing(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    await _listed(world)
    await world.read(-1, SHELL, ("gnu", "tar", "1.35"))
    monkeypatch.setattr(asset_records, "MAX_INLINE_SOFTWARE", 2)
    assert not await world.sweep(0)
    monkeypatch.setattr(asset_records, "MAX_INLINE_SOFTWARE", 3)
    assert await world.sweep(0.1)


async def test_a_silent_device_proves_nothing(world: _World) -> None:
    await _listed(world)
    await world.read(-1, SHELL, contact=-5)
    assert not await world.sweep(0)


async def test_every_source_that_listed_it_must_say_it_is_gone(world: _World) -> None:
    await world.read(-4, SHELL, LIBRARY, source=OTHER_SOURCE, ref="t-1")
    await _listed(world)
    await world.read(-1, SHELL)
    assert not await world.sweep(-0.9)
    await world.read(-0.5, SHELL, source=OTHER_SOURCE, ref="t-1")
    assert await world.sweep(0)


async def test_a_source_that_lists_it_later_must_say_it_is_gone_too(world: _World) -> None:
    """The same version, already recorded from the first source: the second one, then removed, still counts."""
    await _listed(world)
    await world.read(-1.5, SHELL, LIBRARY, source=OTHER_SOURCE, ref="t-1")
    assert not await world.sweep(-1.4)
    assert {entry.source for entry in await presence.recorded(world.session, world.case.id)} == {
        "defender",
        OTHER_SOURCE,
    }
    await world.read(-1, SHELL)
    await world.remove(OTHER_SOURCE)
    assert not await world.sweep(0)


async def test_another_version_the_fix_does_not_settle_keeps_it(world: _World) -> None:
    await _listed(world)
    await world.read(-1, SHELL, ("Acme", "Widget Library", "5.3.12"))
    assert not await world.sweep(0)
