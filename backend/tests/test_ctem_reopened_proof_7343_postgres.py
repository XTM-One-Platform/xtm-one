# SPDX-License-Identifier: Apache-2.0

"""#7343 on PostgreSQL: a pass recorded before a reopening neither closes the case nor proves its devices fixed.

The two laptops of ``test_ctem_pass_coverage_7279_postgres``, through the real writers, the sweep and the repair.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from app.models.ctem_case import DEFAULT_RESOLUTION_KIND, OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.ctem.cases import case_asset_table, cases_store, member_close, member_reopen, pass_coverage
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases.case_asset_retire import HEAL_REASON
from app.services.ctem.core.check_results import BEFORE_REOPENING
from app.services.ctem.repairs import reopened_proof_backfill
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping.case_history import transition
from tests import test_ctem_case_consistency_e2e_6338_postgres as estate
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_pass_coverage_7279_postgres import CVE, HOUR, NOW, A, B, World
from tests.test_work_item_workspace_scope_postgres import _make_user

pytestmark = pytest.mark.integration

KINDS = ["manual", "patch", "close_exposure"]


class Reopened(World):
    """The world of #7279, with a person who reopens the case and what its page says of each device."""

    person: str = ""

    async def move(self, state: str, *, at: Any, actor_kind: str = "user", **said: Any) -> None:
        case, actor = await self.case(), self.person if actor_kind == "user" else "agent-1"
        await cases_store.update_case(
            self.session, case, actor=actor, actor_kind=actor_kind, state=state, now=at, **said
        )
        await self.session.commit()

    async def closed_then_reopened(self, *, kind: str = "manual") -> None:
        await self.open(kind=kind)
        await self.check(A, B)
        assert await self.state() == "resolved"
        await self.move("analyzing", at=NOW + 2 * HOUR, reason="still there")

    async def exposed(self) -> list[str]:
        rows = await case_asset_table.device_rows(self.session, await self.case())
        assert rows is not None
        return sorted(r.name for r in rows if r.exposed)

    async def marks(self) -> list[Any]:
        return [v.get(BEFORE_REOPENING) for v in (await self.case()).validations]

    async def sweep(self, *, at: Any) -> None:
        await case_sweep.sweep(self.session, now=at)
        await self.session.commit()

    async def unmark(self) -> None:
        """The validations as a build before #7343 left them."""
        case = await self.case()
        case.validations = [{k: v for k, v in e.items() if k != BEFORE_REOPENING} for e in case.validations]
        await self.session.commit()

    async def repair(self) -> bool:
        marked = await reopened_proof_backfill.mark_case(self.session, await self.case())
        await self.session.commit()
        return marked


@pytest.fixture
async def world() -> AsyncIterator[Reopened]:
    async with (
        scratch_database("ctemproof7343", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = await estate._org(session, [estate._host(A), estate._host(B)])
        made = Reopened(session, org)
        made.person = str((await _make_user(session, email="person@example.com")).id)
        await made.listed(A, B)
        yield made


# ── a person reopens ────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", KINDS)
async def test_a_reopened_case_has_its_devices_to_act_on_and_stays_open(world: Reopened, kind: str) -> None:
    await world.closed_then_reopened(kind=kind)
    assert await world.exposed() == [A, B]
    await world.sweep(at=NOW + 3 * HOUR)
    assert await world.state() == "analyzing"


@pytest.mark.parametrize("kind", KINDS)
async def test_an_agent_cannot_close_it_again_on_the_old_pass(world: Reopened, kind: str) -> None:
    await world.closed_then_reopened(kind=kind)
    with pytest.raises(rules.CaseRuleError, match="before the case was reopened"):
        await world.move("resolved", at=NOW + 3 * HOUR, actor_kind="agent", evidence="validation read-1")
    assert await world.state() == "analyzing"


@pytest.mark.parametrize("kind", KINDS)
async def test_a_new_pass_closes_it(world: Reopened, kind: str) -> None:
    await world.closed_then_reopened(kind=kind)
    await world.check(A, B, ref="read-2", at=NOW + 3 * HOUR)
    assert await world.state() == "resolved"
    old, new = await world.marks()
    assert old["at"] == (NOW + 2 * HOUR).isoformat() and "devices" not in old and new is None


async def test_a_new_pass_proves_the_devices_a_check_alone_can_prove(world: Reopened) -> None:
    await world.closed_then_reopened(kind="close_exposure")
    await world.check(A, B, ref="read-2", at=NOW + 3 * HOUR)
    assert await world.exposed() == []


async def test_a_new_pass_on_one_device_does_not_borrow_the_old_proof_of_the_other(world: Reopened) -> None:
    await world.closed_then_reopened()
    await world.check(A, ref="read-2", at=NOW + 3 * HOUR)
    assert await world.state() == "analyzing" and await world.left() == [B]
    await world.check(B, ref="read-3", at=NOW + 4 * HOUR)
    assert await world.state() == "resolved"


async def test_the_old_evidence_recorded_again_closes_nothing(world: Reopened) -> None:
    await world.closed_then_reopened()
    await world.check(A, B, at=NOW + 3 * HOUR)
    assert await world.state() == "analyzing" and len(await world.marks()) == 1
    await world.check(A, B, ref="late", at=NOW + 3 * HOUR, observed_at=NOW + HOUR)
    assert await world.state() == "analyzing"
    assert "older than the reopening" in str((await world.events("validation"))[-1].reason)
    # The same reference read again since is a new proof, and both stay in the list.
    await world.check(A, B, at=NOW + 5 * HOUR, observed_at=NOW + 4 * HOUR)
    assert await world.state() == "resolved" and len(await world.marks()) == 3


async def test_a_person_closes_it_by_decision_never_as_proven(world: Reopened) -> None:
    await world.closed_then_reopened()
    await world.move("resolved", at=NOW + 3 * HOUR, evidence="checked by hand")
    assert (await world.case()).resolution_kind == DEFAULT_RESOLUTION_KIND


async def test_a_case_never_reopened_is_read_as_before(world: Reopened) -> None:
    await world.open(kind="close_exposure")
    await world.check(A, B)
    assert await world.exposed() == [] and await world.marks() == [None]
    assert not await world.repair() and await world.marks() == [None]


# ── a source or a check reopens ─────────────────────────────────────────


async def test_the_device_a_sighting_does_not_concern_keeps_its_proof(world: Reopened) -> None:
    await world.open(kind="close_exposure")
    await world.closed_before(A)
    later = NOW + timedelta(days=1)
    await world.listed(B, at=later)
    await world.sight(B, at=later)
    assert await world.state() in OPEN_STATES and await world.exposed() == [B]
    assert [m["devices"] for m in await world.marks()] == [[B]]
    await world.check(B, ref="read-2", at=later + HOUR)
    assert await world.state() == "resolved"


async def test_the_device_a_failed_check_does_not_name_keeps_its_proof(world: Reopened) -> None:
    await world.open(kind="close_exposure")
    await world.check(A, B)
    failed = {"result": "failed", "evidence_type": "exposure"}
    await world.check(B, ref="scan", at=NOW + 2 * HOUR, **failed)
    assert await world.state() in OPEN_STATES and await world.exposed() == [B]
    assert B in (await world.marks())[0]["devices"] and A not in (await world.marks())[0]["devices"]
    await world.check(B, ref="read-2", at=NOW + 3 * HOUR)
    assert await world.state() == "resolved"


async def _source(world: Reopened, *hosts: str, closed: bool, at: Any) -> None:
    for host in hosts:
        said: dict[str, Any] = {
            "organization_id": world.org,
            "provider": "defender",
            "external_id": f"{host}:{CVE}:chrome",
            "now": at,
        }
        if closed:
            await member_close.close_signal_members(world.session, **said)
        else:
            await member_reopen.reopen_signal_members(world.session, **said)
    await world.session.commit()


async def test_a_source_that_reports_one_device_again_then_fixed_closes_on_its_newer_word(world: Reopened) -> None:
    await world.open(kind="close_exposure")
    await world.listed(at=NOW + HOUR)
    await _source(world, A, B, closed=True, at=NOW + HOUR)
    assert await world.state() == "resolved" and await world.exposed() == []
    await world.listed(B, at=NOW + 2 * HOUR)
    await _source(world, B, closed=False, at=NOW + 2 * HOUR)
    assert await world.state() in OPEN_STATES and await world.exposed() == [B]
    await world.listed(at=NOW + 3 * HOUR)
    await _source(world, B, closed=True, at=NOW + 3 * HOUR)
    assert await world.state() == "resolved" and await world.exposed() == []
    assert (await world.marks())[-1] is None


# ── the cases reopened before the upgrade ───────────────────────────────


async def _counts(world: Reopened) -> tuple[int, dict[str, int]]:
    events = await world.session.scalar(select(func.count()).select_from(CtemCaseEvent))
    states = await world.session.execute(select(CtemCase.state, func.count()).group_by(CtemCase.state))
    return int(events or 0), {state: n for state, n in states}


async def test_the_repair_marks_the_reopened_cases_and_moves_none(world: Reopened) -> None:
    # Six cases on the same two devices: closed on a pass, half of them reopened by a person.
    for n in range(6):
        world.case_id = None
        case = CtemCase(
            organization_id=world.org,
            vertical="cyber",
            title=f"Case {n}",
            remediation_kind="close_exposure",
            keys=[f"case:{n}"],
            pinned_issues=[],
            state="validating",
            state_since=NOW,
            validations=[],
        )
        world.session.add(case)
        await world.session.flush()
        world.session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=f"gone-{n}", open=True))
        await world.session.commit()
        world.case_id = case.id
        await world.check(A, B)
        assert await world.state() == "resolved"
        if n % 2:
            await world.move("analyzing", at=NOW + 2 * HOUR, reason="still there")
            await world.unmark()
    before = await _counts(world)
    assert before[1] == {"resolved": 3, "analyzing": 3}
    ids = await reopened_proof_backfill.candidates(world.session)
    marked = []
    for case_id in ids:
        world.case_id = case_id
        marked.append(await world.repair())
    assert marked == [True] * 3 and await _counts(world) == before
    await world.sweep(at=NOW + 3 * HOUR)
    assert (await _counts(world))[1] == before[1]
    for case_id in ids:
        world.case_id = case_id
        assert not await world.repair(), "a second run writes nothing"


@pytest.mark.parametrize("by", ["person", "sighting", "failed", "source"])
async def test_the_repair_writes_the_mark_the_reopening_would_have(world: Reopened, by: str) -> None:
    await world.open(kind="close_exposure")
    if by == "sighting":
        await world.closed_before(A)
        await world.listed(B, at=NOW + timedelta(days=1))
        await world.sight(B, at=NOW + timedelta(days=1))
    elif by == "source":
        await world.listed(at=NOW + HOUR)
        await _source(world, A, B, closed=True, at=NOW + HOUR)
        await _source(world, B, closed=False, at=NOW + 2 * HOUR)
    else:
        await world.check(A, B)
        if by == "person":
            await world.move("analyzing", at=NOW + 2 * HOUR, reason="still there")
        else:
            await world.check(B, ref="scan", at=NOW + 2 * HOUR, result="failed", evidence_type="exposure")
    written = await world.marks()
    assert written[0]
    await world.unmark()
    assert await world.repair() and await world.marks() == written


async def test_a_close_undone_because_no_check_made_it_keeps_the_proofs(world: Reopened) -> None:
    await world.open(kind="close_exposure")
    await world.check(A)
    case = await world.case()
    world.session.add(transition(case, "resolved", NOW + 2 * HOUR))
    world.session.add(transition(case, "analyzing", NOW + 3 * HOUR, reason=HEAL_REASON, keeps_proof=True))
    await world.session.commit()
    assert await world.marks() == [None] and not await world.repair()
    assert await world.exposed() == [B]


def test_two_reopenings_of_one_pass_add_up() -> None:
    from app.services.ctem.core import reopened_proof as proof

    entry = {"provider": "p", "ref": "r", "result": "passed"}
    one = proof.overrule([entry], proof.mark(NOW, ["Lap-A"]))
    two = proof.overrule(one, proof.mark(NOW + HOUR, [B]))
    assert two[0][BEFORE_REOPENING] == {"at": (NOW + HOUR).isoformat(), "devices": [A, B]}
    whole = proof.overrule(two, proof.mark(NOW + 2 * HOUR))
    assert proof.overrule(whole, proof.mark(NOW + 3 * HOUR, [B]))[0][BEFORE_REOPENING] == {
        "at": (NOW + 3 * HOUR).isoformat()
    }
    assert proof.overruled_for(two[0], ["LAP-A"]) and not proof.overruled_for(two[0], ["lap-c"])
    assert (
        not proof.overruled_for(entry, [A])
        and pass_coverage.overruled_by(two, entry, {**entry, "result": "failed"}) is None
    )
