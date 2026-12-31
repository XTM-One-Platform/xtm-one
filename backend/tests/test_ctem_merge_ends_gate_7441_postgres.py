# SPDX-License-Identifier: Apache-2.0

"""A case merge ends the merged case's unanswered gate (#7441), on PostgreSQL with the real functions.

The merge moved the merged case's ``waited`` gate to the survivor and cancelled its card: the survivor then waited on a
decision nobody could answer, and the next ask of the same gate was not recorded.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.agent import Agent
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.platform_timer import PlatformTimer
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_audit, case_fold, case_merge, case_stall, cases_store, gate_answers, gate_pairs
from app.services.ctem.cases.threat_package import record_gate
from app.services.ctem.decisions import case_gate_records, gate_answer
from app.services.ctem.reporting import case_waits, cases_view
from app.services.ctem.scoping import case_history
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 21, 11, 42, tzinfo=UTC)
ASKED = NOW - timedelta(minutes=15)
CHECK = NOW + timedelta(days=14)
GATE = "ctem.remediation.decision"
OTHER_GATE = "ctem.mobilize"


class World:
    def __init__(self, session: AsyncSession, sessions: Any, org: uuid.UUID, user: uuid.UUID, agent: uuid.UUID) -> None:
        self.session, self.sessions, self.org, self.user, self.agent = session, sessions, org, user, agent

    async def case(self, state: str = "remediating", **extra: Any) -> CtemCase:
        case = CtemCase(
            id=uuid.uuid4(),
            organization_id=self.org,
            vertical="cyber",
            title="Decommission the silent computer",
            remediation_kind="upgrade",
            keys=[f"upgrade:{uuid.uuid4()}"],
            pinned_issues=[],
            state=state,
            state_since=NOW - timedelta(days=2),
            **extra,
        )
        self.session.add(case)
        await self.session.commit()
        return case

    async def card(self, case: CtemCase, prefix: str = "ctem:remediation:", **extra: Any) -> WorkItem:
        fields: dict[str, Any] = {"status": "blocked", "needs_human": True, "created_at": ASKED, **extra}
        item = WorkItem(
            id=uuid.uuid4(), user_id=self.user, title="Decide", correlation_key=f"{prefix}{case.id}", **fields
        )
        self.session.add(item)
        await self.session.commit()
        return item

    async def asked(
        self, case: CtemCase, *, at: datetime = ASKED, gate: str = GATE, item: WorkItem | None = None
    ) -> None:
        """The gate the loop records when it files a card: the case waits on a person."""
        named = str(item.id) if item is not None else None
        record_gate(self.session, case, key=gate, outcome="waited", by="the owner", now=at, work_item_id=named)
        await self.session.commit()

    async def reminder(self, case: CtemCase) -> None:
        self.session.add(
            PlatformTimer(
                user_id=self.user,
                agent_id=self.agent,
                correlation_key=f"ctem-loop-reminder:{case.id}",
                due_at=CHECK,
                payload={},
                state="armed",
            )
        )
        await self.session.commit()

    async def merge(self, target: CtemCase, *sources: CtemCase, actor_kind: str = "agent") -> None:
        await case_merge.merge_cases(
            self.session,
            organization_id=self.org,
            vertical="cyber",
            target_id=target.id,
            source_ids=[s.id for s in sources],
            actor="system",
            now=NOW,
            actor_kind=actor_kind,
        )
        await self.session.commit()

    async def reload(self) -> None:
        """Read again what another session wrote."""
        cases = [row for row in self.session.identity_map.values() if isinstance(row, CtemCase)]
        self.session.expire_all()
        for case in cases:
            await self.session.refresh(case)

    async def history(self, case: CtemCase) -> list[CtemCaseEvent]:
        return (await case_history.events_of(self.session, [case.id]))[case.id]

    async def gates(self, case: CtemCase) -> list[tuple[str | None, str | None]]:
        return [(e.to_value, e.evidence) for e in await self.history(case) if e.kind == "gate"]

    async def waits_on(self, case: CtemCase) -> dict[str, Any]:
        """What the case waits on, the same for the list's rows and for the whole history of the case page."""
        await self.session.refresh(case)
        found: list[Any] = []
        columns = (await cases_store.position_events_of(self.session, [case.id]))[case.id]
        for events in (columns, await self.history(case)):
            row: dict[str, Any] = {"id": str(case.id), "state": case.state, "owner_user_id": None}
            row.update(cases_view.case_position(events, cast(Any, None), None, state=case.state))
            await case_stall.with_next_check(self.session, [row])
            await case_waits.with_waits(self.session, [row], self.org, now=NOW, catch_up_read=True)
            found.append(row["waits_on"])
        assert found[0] == found[1]
        return cast("dict[str, Any]", found[0])


@pytest.fixture
async def world() -> AsyncIterator[World]:
    scratch = scratch_database("ctemmergegate", tables=ALL_TABLES, extensions=("vector",))
    async with scratch as db, db.sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        user = User(id=uuid.uuid4(), email="a@test.local", full_name="A", hashed_password="x", role="admin")
        session.add_all([org, user])
        await session.flush()
        agent = Agent(id=uuid.uuid4(), name="Loop", user_id=user.id)
        session.add(agent)
        await session.commit()
        yield World(session, db.sessions, org.id, user.id, agent.id)


async def _waiting(world: World, *, named: bool = False, **card: Any) -> tuple[CtemCase, WorkItem]:
    """A case waiting for a decision, with its open card."""
    case = await world.case("analyzing")
    item = await world.card(case, **card)
    await world.asked(case, item=item if named else None)
    return case, item


@pytest.mark.parametrize("named", [False, True])
async def test_the_survivor_reads_its_next_check_and_records_its_next_decision(world: World, named: bool) -> None:
    """Acceptance 1, 2 and 5."""
    survivor = await world.case()
    await world.reminder(survivor)
    merged, card = await _waiting(world, named=named)
    await world.merge(survivor, merged)

    await world.session.refresh(card)
    assert card.status == "cancelled"
    assert await world.waits_on(survivor) == {"kind": "check", "at": CHECK.isoformat(), "facet": "time"}
    assert survivor.state == "remediating"
    assert await world.gates(survivor) == [("waited", None), ("cancelled", gate_answers.CASE_MERGED)]

    served = [
        {"at": e.at, "actor": e.actor, "kind": e.kind, "from": e.from_value, "to": e.to_value, "reason": e.reason}
        | {"evidence": e.evidence, "work_item_id": e.work_item_id}
        for e in await world.history(survivor)
    ]
    annotated = case_audit.annotate(served)
    ask = next(e for e in annotated if e["kind"] == "gate" and e["to"] == "waited")
    end = next(e for e in annotated if e["kind"] == "gate" and e["to"] == "cancelled")
    assert ask["answer"]["outcome"] == "cancelled"
    # Counted as the platform's, never as a decision a person took.
    assert end["autonomy"] == case_audit.SYSTEM
    [record] = case_gate_records.resolve(annotated, [])
    assert (record["status"], record["answered_by"]) == ("cancelled", None)

    record_gate(
        world.session,
        survivor,
        key=GATE,
        outcome="waited",
        by="the owner",
        now=NOW + timedelta(hours=1),
        history=await world.history(survivor),
    )
    await world.session.commit()
    assert survivor.state == "waiting_decision"
    assert (await world.gates(survivor))[-1] == ("waited", None)
    assert (await world.waits_on(survivor))["gate"] == GATE


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("own_first", [False, True])
async def test_the_survivors_own_decision_stays_named_and_dated(world: World, named: bool, own_first: bool) -> None:
    """Acceptance 3: asked before or after the merged case's, with or without its item named."""
    survivor = await world.case("analyzing")
    own = await world.card(survivor)
    at = ASKED + timedelta(minutes=-5 if own_first else 5)
    await world.asked(survivor, at=at, item=own if named else None)
    merged, _card = await _waiting(world)
    await world.merge(survivor, merged)
    wait = await world.waits_on(survivor)
    assert (wait["kind"], wait["gate"], wait["at"]) == ("decision", GATE, at.isoformat())
    assert survivor.state == "waiting_decision"

    # Its answer still pairs its own wait.
    await gate_answer.apply_answer(world.session, own, option="act_now", by=str(world.user), now=NOW)
    await world.session.commit()
    assert ("answered", "act_now") in await world.gates(survivor)


async def test_several_merged_cases_waiting_on_one_gate_end_in_one_merge(world: World) -> None:
    survivor = await world.case()
    await world.reminder(survivor)
    merged = [(await _waiting(world))[0] for _ in range(3)]
    other = await world.case("analyzing")
    await world.card(other, "ctem:f1:case-mobilize:")
    await world.asked(other, gate=OTHER_GATE)
    await world.merge(survivor, *merged, other)
    assert (await world.waits_on(survivor))["kind"] == "check"
    assert [g for g, _ in await world.gates(survivor)].count("cancelled") == 4


@pytest.mark.parametrize("own_card", [True, False])
async def test_two_decommission_cases_of_one_computer_fold_to_the_survivors_own_wait(
    world: World, own_card: bool
) -> None:
    """The sweep folds the cases of one computer (#7440) through ``fold_cases``: the merged one was waiting."""
    survivor, merged = await world.case("analyzing"), await world.case("analyzing")
    for case, spelling in ((survivor, "macbook pro"), (merged, "macbook-pro")):
        case.remediation_kind, case.keys = "decommission", [f"decommission:asset/{spelling}"]
    await world.reminder(survivor)
    own_at = ASKED - timedelta(hours=1)
    if own_card:
        await world.card(survivor, created_at=own_at)
        await world.asked(survivor, at=own_at)
    card = await world.card(merged)
    await world.asked(merged)
    assert await case_fold.fold_cases(
        world.session, world.org, "cyber", survivor, [merged], "the cases of one computer", NOW
    )
    await world.session.commit()
    await world.session.refresh(card)
    assert card.status == "cancelled"
    wait = await world.waits_on(survivor)
    if own_card:
        assert (wait["kind"], wait["gate"], wait["at"]) == ("decision", GATE, own_at.isoformat())
        assert survivor.state == "waiting_decision"
    else:
        assert wait == {"kind": "check", "at": CHECK.isoformat(), "facet": "time"}
        assert survivor.state == "analyzing"


async def test_a_wait_asked_twice_ends_whole(world: World) -> None:
    survivor = await world.case()
    await world.reminder(survivor)
    merged, _card = await _waiting(world)
    await world.asked(merged, at=ASKED + timedelta(seconds=44))
    await world.merge(survivor, merged)
    assert (await world.waits_on(survivor))["kind"] == "check"


async def _held(world: World, survivor: CtemCase) -> WorkItem:
    """A merged case whose card a run holds, merged by an agent: the card is left to its run."""
    merged, card = await _waiting(world, claimed_by_run_id=uuid.uuid4(), claimed_at=NOW)
    card.status = "claimed"
    await world.session.commit()
    await world.merge(survivor, merged)
    await world.session.refresh(card)
    assert card.status == "claimed"
    assert [g for g, _ in await world.gates(survivor)] == ["waited"]
    return card


async def test_a_card_left_to_its_run_keeps_its_wait_until_it_is_answered(world: World) -> None:
    survivor = await world.case()
    await world.reminder(survivor)
    card = await _held(world, survivor)
    assert (await world.waits_on(survivor))["kind"] == "decision"

    assert await gate_answer.apply_answer(
        world.session, card, option="accept_risk", by=str(world.user), text="fine", now=NOW
    )
    await world.session.commit()
    events = [e for e in await world.history(survivor) if e.to_value == "answered"]
    assert [(e.reason, e.evidence, e.work_item_id) for e in events] == [(str(world.user), "accept_risk", str(card.id))]
    # The card was about the merged case: its answer is kept, and accepts nothing on the survivor by itself.
    assert (await world.waits_on(survivor))["kind"] == "check"
    assert survivor.state == "remediating"


async def _both_open(world: World, *, named: bool, own_first: bool) -> tuple[CtemCase, WorkItem, WorkItem, str]:
    """A survivor waiting on its own card, and on the card of a merged case a run holds, on one gate."""
    survivor = await world.case("analyzing")
    own = await world.card(survivor)
    at = ASKED + timedelta(minutes=-5 if own_first else 5)
    await world.asked(survivor, at=at, item=own if named else None)
    merged, held = await _waiting(world, claimed_by_run_id=uuid.uuid4(), claimed_at=NOW)
    held.status = "claimed"
    await world.session.commit()
    await world.merge(survivor, merged)
    await world.session.refresh(held)
    assert held.status == "claimed"
    return survivor, own, held, at.isoformat()


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("own_first", [False, True])
async def test_the_answer_to_a_merged_card_leaves_the_survivors_own_decision_open(
    world: World, named: bool, own_first: bool
) -> None:
    from app.services.builtin_tools.ctem_cases import _same_gate

    survivor, own, held, at = await _both_open(world, named=named, own_first=own_first)
    assert await gate_answer.apply_answer(world.session, held, option="act_now", by=str(world.user), now=NOW)
    await world.session.commit()
    wait = await world.waits_on(survivor)
    assert (wait["kind"], wait["gate"], wait["at"]) == ("decision", GATE, at)
    assert survivor.state == "waiting_decision"
    # The run that reads the merged card's answer writes it again: already recorded.
    again = {"key": GATE, "outcome": "answered", "option": "act_now", "work_item_id": str(held.id)}
    assert _same_gate(await world.history(survivor), again)

    later = NOW + timedelta(minutes=5)
    assert await gate_answer.apply_answer(world.session, own, option="act_now", by=str(world.user), now=later)
    await world.session.commit()
    answers = [e.work_item_id for e in await world.history(survivor) if e.to_value == "answered"]
    assert answers == [str(held.id), str(own.id)]
    assert survivor.state != "waiting_decision"
    assert gate_pairs.open_waits(await world.history(survivor)) == []


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("own_first", [False, True])
async def test_the_survivors_own_answer_never_loses_the_merged_cards(
    world: World, named: bool, own_first: bool
) -> None:
    survivor, own, held, _at = await _both_open(world, named=named, own_first=own_first)
    assert await gate_answer.apply_answer(world.session, own, option="act_now", by=str(world.user), now=NOW)
    await world.session.commit()
    assert [w.work_item_id for w in gate_pairs.open_waits(await world.history(survivor))] == [str(held.id)]
    later = NOW + timedelta(minutes=5)
    assert await gate_answer.apply_answer(world.session, held, option="accept_risk", by=str(world.user), now=later)
    await world.session.commit()
    history = await world.history(survivor)
    assert [e.work_item_id for e in history if e.to_value == "answered"] == [str(own.id), str(held.id)]
    assert gate_pairs.open_waits(history) == []


@pytest.mark.parametrize("status", ["done", "cancelled"])
async def test_a_card_left_to_its_run_ends_its_wait_when_it_ends(
    world: World, status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import database
    from app.services import work_item
    from app.services.company_managed_writes import person_writer

    monkeypatch.setattr(database, "async_session", world.sessions)
    survivor = await world.case()
    await world.reminder(survivor)
    card = await _held(world, survivor)
    await work_item.complete_work_item(
        str(card.id), user_id=str(world.user), status=status, writer=person_writer(is_admin=False)
    )
    await world.reload()
    assert (await world.gates(survivor))[-1] == ("cancelled", gate_answers.CASE_MERGED)
    assert (await world.waits_on(survivor))["kind"] == "check"


async def test_a_card_handed_to_the_survivor_keeps_its_wait(world: World) -> None:
    survivor, merged = await world.case(), await world.case("analyzing")
    draft = await world.card(merged)
    draft.correlation_key = "opencti:pir-desk:approval:draft:one"
    draft.payload = {"ctem_case_id": str(merged.id), "draft_scope": "hunt"}
    await world.session.commit()
    await world.asked(merged, gate="ctem.analyst_review")
    await world.merge(survivor, merged)
    assert (await world.waits_on(survivor))["gate"] == "ctem.analyst_review"
    assert [g for g, _ in await world.gates(survivor)] == ["waited"]


async def test_a_survivor_parked_with_no_card_left_is_handed_to_its_loop(world: World) -> None:
    survivor, own = await _waiting(world)
    own.status, own.needs_human, own.completed_at = "cancelled", None, ASKED + timedelta(minutes=5)
    await world.session.commit()
    merged, _card = await _waiting(world)
    await world.merge(survivor, merged)
    assert survivor.state == "analyzing"
    assert (await world.waits_on(survivor))["kind"] == "none"
    assert [e.kind for e in await world.history(survivor)].count("loop_requested") == 1


async def test_a_survivor_waiting_with_no_card_on_purpose_is_left(world: World) -> None:
    """A review may wait on the analyst's mark in OpenCTI, with no card."""
    survivor = await world.case("analyzing")
    await world.asked(survivor, gate="ctem.analyst_review")
    merged, _card = await _waiting(world)
    await world.merge(survivor, merged)
    assert survivor.state == "waiting_decision"
    assert (await world.waits_on(survivor))["gate"] == "ctem.analyst_review"


async def test_a_card_a_fold_supersedes_ends_its_gate(world: World) -> None:
    """Acceptance 4."""
    survivor, card = await _waiting(world)
    assert await case_fold.supersede_after_fold(world.session, survivor, 1, None, NOW) == 1
    await world.session.commit()
    await world.session.refresh(card)
    assert card.status == "cancelled"
    assert survivor.state == "analyzing"
    assert (await world.gates(survivor))[-1] == ("cancelled", gate_answers.DECISION_WITHDRAWN)
    again = await world.card(survivor, created_at=NOW)
    record_gate(
        world.session,
        survivor,
        key=GATE,
        outcome="waited",
        now=NOW + timedelta(minutes=1),
        history=await world.history(survivor),
        work_item_id=str(again.id),
    )
    await world.session.commit()
    assert survivor.state == "waiting_decision"
    assert (await world.gates(survivor))[-1] == ("waited", None)


async def _before(world: World, survivor: CtemCase, *merged: CtemCase, status: str = "cancelled") -> None:
    """The store as a build before the fix left it: the events moved, the cards ended, the waits open."""
    for case in merged:
        for event in await world.history(case):
            event.case_id = survivor.id
        cards = await world.session.execute(select(WorkItem).where(WorkItem.correlation_key.contains(str(case.id))))
        for card in cards.scalars():
            card.status, card.completed_at = status, None if status == "blocked" else NOW
            card.needs_human = status == "blocked"
        world.session.add(
            CtemCaseEvent(
                case_id=survivor.id, actor="system", kind="merge", at=NOW, from_value=str(case.id), to_value="k"
            )
        )
        await world.session.flush()
        await world.session.delete(case)
    await world.session.commit()


async def _repair(world: World, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    from app.core import database
    from app.services.ctem.repairs import merged_gate_backfill

    monkeypatch.setattr(database, "async_session", world.sessions)
    out = await merged_gate_backfill.run_repair()
    await world.reload()
    return out


async def test_the_repair_corrects_the_cases_already_left_this_way(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance 6: once, with no state move, no decision and no request to the loop."""
    survivor, folded = await world.case(), await world.case("analyzing")
    await world.reminder(survivor)
    await _before(world, survivor, (await _waiting(world))[0])
    superseded = await world.card(folded, status="cancelled", needs_human=None, completed_at=NOW)
    superseded.result = case_fold.SUPERSEDED_DECISION_RESULT
    await world.asked(folded)
    world.session.add(CtemCaseEvent(case_id=folded.id, actor="system", kind="loop_requested", at=NOW))
    await world.session.commit()
    assert (await world.waits_on(survivor))["kind"] == "decision"
    items = await world.session.scalar(select(func.count()).select_from(WorkItem))
    events = await world.session.scalar(select(func.count()).select_from(CtemCaseEvent))

    assert await _repair(world, monkeypatch) == {"read": 2, "ended": 2, "failed": 0}
    assert (await world.waits_on(survivor))["kind"] == "check"
    assert (await world.gates(survivor))[-1] == ("cancelled", gate_answers.CASE_MERGED)
    assert (await world.gates(folded))[-1] == ("cancelled", gate_answers.DECISION_WITHDRAWN)
    ended = [e for e in await world.history(survivor) if e.to_value == "cancelled"]
    assert [e.at for e in ended] == [NOW]
    await world.session.refresh(folded)
    assert folded.state == "waiting_decision"
    assert await world.session.scalar(select(func.count()).select_from(WorkItem)) == items
    assert await world.session.scalar(select(func.count()).select_from(CtemCaseEvent)) == (events or 0) + 2

    assert (await _repair(world, monkeypatch))["ended"] == 0


async def test_the_repair_leaves_every_wait_that_may_be_real(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    held = await world.case()
    await _before(world, held, (await _waiting(world))[0], status="blocked")
    own, _card = await _waiting(world)
    await _before(world, own, (await _waiting(world))[0])
    # No card is found: nothing says the wait is not on purpose.
    bare = await world.case("analyzing")
    await world.asked(bare)
    await _before(world, bare, await world.case())
    # Its own wait has no card, and one merged card is found: which wait is which is not known.
    mixed = await world.case("analyzing")
    await world.asked(mixed, at=ASKED + timedelta(minutes=-20))
    late, late_card = await _waiting(world)
    late_card.created_at = ASKED + timedelta(minutes=-25)
    await _before(world, mixed, late)
    cases = [held, own, bare, mixed]
    before = [await world.gates(c) for c in cases]
    assert await _repair(world, monkeypatch) == {"read": 4, "ended": 0, "failed": 0}
    assert [await world.gates(c) for c in cases] == before


async def test_the_repair_leaves_a_case_another_writer_holds(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    survivor = await world.case()
    await _before(world, survivor, (await _waiting(world))[0])
    async with world.sessions() as other:
        await other.execute(select(CtemCase).where(CtemCase.id == survivor.id).with_for_update())
        assert (await _repair(world, monkeypatch))["ended"] == 0
    assert (await _repair(world, monkeypatch))["ended"] == 1


def test_an_end_that_names_no_known_wait_ends_its_gate() -> None:
    """An older history: the wait names no item, the end does."""
    waited = SimpleNamespace(kind="gate", from_value=GATE, to_value="waited", at=ASKED, work_item_id=None)
    ended = SimpleNamespace(kind="gate", from_value=GATE, to_value="cancelled", at=NOW, work_item_id="x")
    assert gate_answers.unpaired_waited([waited, ended], GATE) is None
