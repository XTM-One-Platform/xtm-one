# SPDX-License-Identifier: Apache-2.0

"""#6862 on PostgreSQL: the version a signal reports stops holding an accepted risk once it is proven removed.

The letters are the rows of the issue's table. The inventory is written by its own code, as in the file of the presence.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.cases import scoping_verdicts, validation_record
from app.services.ctem.risks import accepted_presence as presence
from app.services.ctem.scoping import open_cases
from tests import test_ctem_accepted_presence_6862_postgres as inventory
from tests import test_ctem_unaffected_close_hold_6661_postgres as base

pytestmark = pytest.mark.integration

world = inventory.world
World = inventory._World
SHELL, LIBRARY = inventory.SHELL, ("Acme", "Widget Library", "5.3.13.0")
NEWER = ("Acme", "Widget Library", "6.2.18")
REPORTED = {"software": ["Widget Library"], "running_version": "5.3.13.0"}
RANGE = {"software_versions": ["Widget Library 5.3 (<5.3.18)"]}
NO_FIX: dict[str, Any] = {"fixed_versions": None}
FIXES = [pytest.param({}, id="D, fix known"), pytest.param(NO_FIX, id="K, no fix")]


async def _listed(
    world: World, *software: inventory.Software, evidence: dict[str, Any] = REPORTED, **over: Any
) -> None:
    await world.read(-4, SHELL, *(software or (LIBRARY,)))
    await world.accept(evidence=evidence, **over)
    assert not await world.sweep(-2)


@pytest.mark.parametrize("over", FIXES)
async def test_the_reported_version_listed_then_gone_ends_it(world: World, over: dict[str, Any]) -> None:
    await _listed(world, **over)
    await world.read(-1, SHELL)
    assert await world.sweep(0)
    closed = str((await world.events("state"))[-1].evidence)
    assert "version 5.3.13.0 of its signal is gone; Widget Library 5.3.13.0 listed by defender on 2026-12-23" in closed


@pytest.mark.parametrize("over", FIXES)
async def test_a_version_the_inventory_never_listed_keeps_it(world: World, over: dict[str, Any]) -> None:
    await world.read(-4, SHELL)
    await world.accept(evidence=REPORTED, **over)
    assert not await world.sweep(-2)
    await world.read(-1, SHELL, ("gnu", "tar", "1.35"))
    assert not await world.sweep(0)


@pytest.mark.parametrize("over", FIXES)
async def test_another_version_was_the_one_listed(world: World, over: dict[str, Any]) -> None:
    """The copy the signal saw is not the one the inventory read."""
    await _listed(world, ("Acme", "Widget Library", "5.3.9"), **over)
    await world.read(-1, SHELL)
    assert not await world.sweep(0)


@pytest.mark.parametrize("over", FIXES)
@pytest.mark.parametrize(
    "read",
    [
        pytest.param({"unread": True}, id="failed"),
        pytest.param({"software": ()}, id="empty"),
        pytest.param({"contact": -5}, id="silent device"),
    ],
)
async def test_a_read_that_says_nothing_keeps_it(world: World, over: dict[str, Any], read: dict[str, Any]) -> None:
    await _listed(world, **over)
    await world.read(-1, *read.get("software", (SHELL,)), **{k: v for k, v in read.items() if k != "software"})
    assert not await world.sweep(0)


@pytest.mark.parametrize("over", FIXES)
async def test_a_signal_that_reports_it_again_holds_until_a_later_read(world: World, over: dict[str, Any]) -> None:
    await _listed(world, **over)
    await world.read(-1, SHELL)
    signal = (await world.session.execute(select(CtemSignal))).scalar_one()
    signal.last_seen_at = inventory._at(-0.5)
    assert not await world.sweep(0)
    await world.read(0.5, SHELL, ("gnu", "tar", "1.35"))
    assert await world.sweep(1)


async def test_a_version_told_in_text_only_stays_without_a_fix(world: World) -> None:
    """A: nothing says which version the signal is about."""
    await _listed(world, evidence={"software": ["Widget Library"], "note": "version 5.3.13.0"}, **NO_FIX)
    await world.read(-1, SHELL)
    assert not await world.sweep(0)


@pytest.mark.parametrize("over", FIXES)
@pytest.mark.parametrize("known", [True, False], ids=["range known", "range not known"])
async def test_another_version_left_is_judged_on_the_range(world: World, over: dict[str, Any], known: bool) -> None:
    """E with a fix, J without."""
    await _listed(world, evidence={**REPORTED, **(RANGE if known else {})}, **over)
    await world.read(-1, SHELL, NEWER)
    assert await world.sweep(0) is known


async def test_another_version_left_in_the_range_keeps_it(world: World) -> None:
    await _listed(world, evidence={**REPORTED, **RANGE}, **NO_FIX)
    await world.read(-1, SHELL, ("Acme", "Widget Library", "5.3.15"))
    assert not await world.sweep(0)


async def test_both_versions_listed_keep_it(world: World) -> None:
    """F."""
    await _listed(world, LIBRARY, NEWER, evidence={**REPORTED, **RANGE}, **NO_FIX)
    assert not await world.sweep(0)


async def test_another_version_left_is_read_after_the_acceptance(world: World) -> None:
    """H: read before the acceptance, it says nothing of what was accepted."""
    await world.read(-4, SHELL, NEWER)
    await world.accept(evidence={**REPORTED, **RANGE})
    assert not await world.sweep(0)


async def test_a_version_on_the_fix_line_resolves_as_before(world: World) -> None:
    """I."""
    await _listed(world)
    await world.read(-1, SHELL, ("Acme", "Widget Library", "5.3.39"))
    assert await world.sweep(0)
    # A second sweep changes nothing.
    before = len(await world.events("state"))
    assert await close.close_unaffected_patch_cases(world.session, now=inventory._at(1)) == 0
    assert len(await world.events("state")) == before


async def test_a_conclusive_check_still_ends_a_risk_told_in_text(world: World) -> None:
    """A."""
    evidence = {"software": ["Widget Library"], "note": "version 5.3.13.0"}
    await _listed(world, NEWER, evidence=evidence, validation_plan=True, **NO_FIX)
    case = await open_cases.locked_case(world.session, world.case.id)
    assert case is not None
    await validation_record.record_validation(
        world.session, case, provider="openaev", kind="simulation", ref="run-1", result="passed",
        conclusive=True, now=inventory.NOW,
    )  # fmt: skip
    await world.session.commit()
    await world.session.refresh(world.case)
    assert world.case.state == "resolved"


async def test_every_version_the_signal_reports_was_listed(world: World) -> None:
    await _listed(world, evidence={**REPORTED, "running_version": ["5.3.13.0", "5.3.12"]}, **NO_FIX)
    await world.read(-1, SHELL)
    assert not await world.sweep(0)


@pytest.mark.parametrize("named", [("Widget Library",), (), ("Gadget Tool",)])
async def test_the_removal_of_one_product_says_nothing_of_another(world: World, named: tuple[str, ...]) -> None:
    """Two products on the case, only the second ever listed: its removal ends the risk of a signal about it alone."""
    fixes = {"Widget Library": "5.3.18", "Gadget Tool": "2.0"}
    await _listed(world, ("Acme", "Gadget Tool", "1.0"), evidence={"software": list(named)}, fixed_versions=fixes)
    await world.read(-1, SHELL)
    assert await world.sweep(0) is (named == ("Gadget Tool",))


async def test_a_scoping_that_found_it_affected_is_answered_by_the_removal(world: World) -> None:
    await _listed(world)
    base._scope(world.session, world.case, scoping_verdicts.SCOPING_AFFECTED)
    await world.read(-1, SHELL)
    assert await world.sweep(0)


async def test_an_open_case_waits_on_its_signal_as_before(world: World) -> None:
    await world.read(-4, SHELL, LIBRARY)
    await world.accept(evidence=REPORTED, state="waiting_decision", accepted_until=None, accepted_reason=None)
    await world.read(-1, SHELL)
    assert not await base._settle(world.session, world.case, inventory.NOW)
    assert await world.events(presence.KIND) == []
