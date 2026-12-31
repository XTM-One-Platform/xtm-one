# SPDX-License-Identifier: Apache-2.0

"""#7453 on PostgreSQL: an issue closed on proof stays closed when its device later goes quiet, and the wrong
reopenings of an earlier build are undone once.

One CVE on two products of one device, through the reads of ``test_ctem_silent_device_6632_postgres``: the finding of
the product that leaves the list first has no row of its own afterwards.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select, update

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_profile import OrganizationProfileRecord
from app.models.work_item import WorkItem
from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
from app.services.ctem.cases import member_reopen, source_closed, source_reopen
from app.services.ctem.repairs import silent_reopening_undo
from app.services.ctem.scoping import advisory_members
from app.services.ctem.scoping.acceptance_fill import fill_cases
from app.services.ctem.scoping.case_history import transition
from app.services.inventory import asset_store
from tests.test_ctem_silent_device_6632_postgres import DAY, DEVICE, KEY, START, World, _activity, _record, world
from tests.test_work_item_workspace_scope_postgres import _make_user

pytestmark = pytest.mark.integration
__all__ = ["world"]

FIRST = {**_record(), "external_id": KEY.replace("apple/macos", "apple/safari"), "product": "safari"}
OTHER = FIRST["external_id"]
LAST = START + 5 * DAY


async def _signal(world: World, key: str = OTHER) -> CtemSignal:
    query = select(CtemSignal).where(CtemSignal.source_external_id == key)
    found: CtemSignal = (await world.session.execute(query)).scalar_one()
    return found


async def _is_open(world: World, key: str = OTHER) -> bool:
    signal = await _signal(world, key)
    query = select(CtemCaseIssue.open).where(CtemCaseIssue.external_id == str(signal.id))
    return bool((await world.session.execute(query)).scalar_one())


async def _marked(world: World) -> bool:
    return bool(((await _signal(world)).decision or {}).get(CLOSED_AT_SOURCE))


async def _case(world: World) -> CtemCase:
    world.session.expire_all()
    case: CtemCase = (await world.session.execute(select(CtemCase))).scalar_one()
    return case


async def _seen(world: World, at: datetime = START) -> None:
    """The date the signals were last seen: the routing writes the clock of the machine."""
    await world.session.execute(update(CtemSignal).values(last_seen_at=at, observed_at=at))
    await world.session.commit()


async def _listed(world: World) -> uuid.UUID:
    """Both products listed, on one open case."""
    await world.read(START, [_record(), FIRST], _activity("Active", START))
    case_id = await world.open_case(KEY, OTHER)
    await _seen(world)
    return case_id


async def _proven(world: World) -> uuid.UUID:
    """Both products gone in two reads of a device that still speaks: both issues closed, the case resolved."""
    case_id = await _listed(world)
    await world.read(START + DAY, [_record()], _activity("Active", START + DAY))
    await _seen(world)
    await world.read(START + 2 * DAY, [], _activity("Active", START + 2 * DAY))
    assert not await _is_open(world) and not await _is_open(world, KEY) and await world.state() == "resolved"
    return case_id


async def _goes_quiet(world: World, how: str) -> Any:
    if how == "inactive":
        return await world.read(START + 8 * DAY, [], _activity("Inactive", LAST))
    # Another finding of the device, listed once then held: the device sends no data any more.
    await world.read(START + 6 * DAY, [_record(7)], _activity("Active", START + 6 * DAY))
    return await world.read(START + 7 * DAY, [], _activity("NoSensorData", START + 7 * DAY))


# ── the live rule ───────────────────────────────────────────────────────


@pytest.mark.parametrize("how", ["inactive", "another finding held"])
@pytest.mark.parametrize("by", ["source", "person"])
async def test_an_issue_closed_on_proof_stays_closed_when_the_device_goes_quiet(
    world: World, how: str, by: str
) -> None:
    case_id = await _proven(world)
    if by == "person":
        person = await _make_user(world.session, email="person@example.com")
        said = {"actor": str(person.id), "kind": "state", "to_value": "resolved"}
        world.session.add(CtemCaseEvent(case_id=case_id, at=datetime.now(UTC), **said))
        await world.session.commit()
    done = await _goes_quiet(world, how)
    assert "reopened" not in done
    assert not await _is_open(world) and not await _is_open(world, KEY) and await world.state() == "resolved"
    assert await _marked(world)


async def test_an_open_issue_with_no_finding_is_still_held_on_a_silent_device(world: World) -> None:
    await _listed(world)
    await world.read(START + DAY, [_record()], _activity("Inactive", START))
    await _seen(world)
    done = await world.read(START + 2 * DAY, [], _activity("Inactive", START))
    assert done["closed"] == 0 and await _is_open(world) and await _is_open(world, KEY)


async def test_an_issue_closed_on_silence_by_an_older_build_still_reopens(world: World) -> None:
    await _proven(world)
    # Last listed after the last contact: what #6632 repairs.
    await _seen(world, START + 6 * DAY)
    done = await world.read(START + 8 * DAY, [], _activity("Inactive", LAST))
    assert done["reopened"] >= 1 and await _is_open(world) and await world.state() != "resolved"


async def test_a_finding_listed_again_reopens(world: World) -> None:
    await _proven(world)
    await world.read(START + 3 * DAY, [_record(), FIRST], _activity("Active", START + 3 * DAY))
    assert await _is_open(world) and await _is_open(world, KEY) and await world.state() != "resolved"


async def _keys(world: World) -> set[str]:
    return await source_closed.closed_keys(
        world.session, organization_id=world.org, provider="defender", keys=[KEY, OTHER]
    )


async def test_one_open_signal_of_the_same_id_keeps_the_rule_of_an_open_finding(world: World) -> None:
    await _proven(world)
    assert await _keys(world) == {KEY, OTHER}
    signal = await _signal(world)
    case = CtemCase(organization_id=world.org, title="Twin", remediation_kind="patch", keys=["t"], state="analyzing")
    world.session.add(case)
    await world.session.flush()
    twin_case = case.id
    skipped = {"_sa_instance_state", "id", "dedupe_key", "case_id", "decision"}
    values = {c.key: getattr(signal, c.key) for c in CtemSignal.__mapper__.column_attrs if c.key not in skipped}
    twin = CtemSignal(**values, id=uuid.uuid4(), dedupe_key="twin", case_id=case.id, decision={})
    world.session.add(twin)
    world.session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(twin.id), open=True))
    await world.session.commit()
    assert await _keys(world) == {KEY}
    done = await world.read(START + 8 * DAY, [], _activity("Inactive", LAST))
    twin_issue = select(CtemCaseIssue.open).where(CtemCaseIssue.case_id == twin_case)
    assert done["held"] >= 1 and (await world.session.execute(twin_issue)).scalar_one(), "no proof closes it"


async def test_a_marked_signal_folded_in_an_open_issue_keeps_its_mark(world: World) -> None:
    await world.read(START, [_record(), FIRST], _activity("Active", START))
    await world.open_case(KEY)
    member, folded = await _signal(world, KEY), await _signal(world)
    folded.case_id, folded.state = member.case_id, "case_opened"
    folded.decision = {**(folded.decision or {}), advisory_members.FOLDED_INTO: f"signal:{member.id}"}
    await _seen(world)
    await world.read(START + DAY, [_record()], _activity("Active", START + DAY))
    await _seen(world)
    assert await _marked(world) and await _is_open(world, KEY)
    # Silent while the other product is still listed: the mark stays, the issue waits for the last finding.
    await world.read(START + 2 * DAY, [_record()], _activity("Inactive", START + DAY))
    assert await _marked(world) and await _is_open(world, KEY)
    await _seen(world)
    await world.read(START + 3 * DAY, [], _activity("Active", START + 3 * DAY))
    assert not await _is_open(world, KEY) and await world.state() == "resolved"


@pytest.mark.parametrize("issue_too", [True, False])
async def test_a_case_a_person_reopened_is_not_closed_by_a_silent_device(world: World, issue_too: bool) -> None:
    case_id = await _proven(world)
    person = str((await _make_user(world.session, email="person@example.com")).id)
    case = await _case(world)
    now = datetime.now(UTC)
    world.session.add(transition(case, "analyzing", now, actor=person, reason="still there"))
    if issue_too:
        await world.session.execute(update(CtemCaseIssue).values(open=True))
        for key in (KEY, OTHER):
            ref = f"signal:{(await _signal(world, key)).id}"
            said = {"actor": person, "kind": "issue_reopened", "issue": ref}
            world.session.add(CtemCaseEvent(case_id=case_id, at=now, **said))
    await world.session.commit()
    done = await world.read(START + 8 * DAY, [], _activity("Inactive", LAST))
    assert await world.state() == "analyzing" and "reopened" not in done
    assert await _is_open(world) is issue_too


# ── the upgrade step ────────────────────────────────────────────────────


async def _reopened(world: World, *keys: str) -> None:
    """What a build before #7453 wrote on a later silence."""
    for key in keys or (OTHER,):
        await member_reopen.reopen_signal_members(
            world.session,
            organization_id=world.org,
            provider="defender",
            external_id=key,
            note=source_reopen._UNPROVEN.format(provider="defender", key=key),
            source_closed_only=True,
        )
    await world.session.commit()
    assert await _is_open(world, (keys or (OTHER,))[0])


async def _record_of(world: World, *, sent: datetime | None, contact: datetime = LAST) -> None:
    """The device in the inventory, its sensor silent since *contact*, its last data dated *sent*."""
    row = {
        "name": f"mac-{DEVICE}",
        "category": "host",
        "source": "defender",
        "external_id": DEVICE,
        "last_seen": contact.isoformat(),
        "sensor_status": "silent",
        "sensor_active_at": sent.isoformat() if sent else "",
    }
    profile = {"assets_exposure": [row]}
    world.session.add(OrganizationProfileRecord(organization_id=world.org, revision=1, profile=profile, source="api"))
    await world.session.flush()
    assert await asset_store.ensure_built(world.session) == world.org
    # What the scope gate writes: the inventory assets it matched each signal to.
    for signal in (await world.session.execute(select(CtemSignal))).scalars():
        signal.decision = {**(signal.decision or {}), "reconcile": {"assets": [f"mac-{DEVICE}"]}}
    await world.session.commit()


async def _checked(world: World, at: datetime, **over: Any) -> None:
    case = await _case(world)
    entry = {
        "provider": "xtm_one", "kind": "retest", "ref": f"read-{at:%d}", "result": "passed", "conclusive": True,
        "evidence_type": "remediation", "at": at.isoformat(),
        "running_versions": [{"asset": f"mac-{DEVICE}", "product": "macos", "version": "26.7"}],
    }  # fmt: skip
    case.validations = [*(case.validations or []), {**entry, **over}]
    await world.session.commit()


async def _undo(world: World) -> int:
    done = await silent_reopening_undo.undo(world.session, await _case(world))
    await world.session.commit()
    return done


async def _events(world: World, kind: str) -> int:
    query = select(func.count()).select_from(CtemCaseEvent).where(CtemCaseEvent.kind == kind)
    return int((await world.session.execute(query)).scalar_one())


@pytest.mark.parametrize("proof", ["check", "sensor data"])
async def test_a_wrong_reopening_is_undone_once_and_the_case_resolves_again(world: World, proof: str) -> None:
    case_id = await _proven(world)
    await _reopened(world)
    assert await world.state() == "new"
    await _record_of(world, sent=LAST if proof == "sensor data" else None)
    if proof == "check":
        await _checked(world, START + 2 * DAY)
    assert await silent_reopening_undo.candidates(world.session) == [case_id]
    assert await _undo(world) == 1
    # #6858: the reference of the first close passed already, and the case resolves all the same.
    assert not await _is_open(world) and await world.state() == "resolved"
    assert (await _case(world)).resolution_kind == "fixed" and await _marked(world)
    assert await silent_reopening_undo.candidates(world.session) == [] and await _undo(world) == 0
    done = await world.read(START + 8 * DAY, [], _activity("Inactive", LAST))
    assert "reopened" not in done and await world.state() == "resolved"


@pytest.mark.parametrize(
    "why", ["no date", "check-in alone", "silent since the listing", "old check", "failed check", "another device"]
)
async def test_an_issue_without_a_dated_proof_stays_open(world: World, why: str) -> None:
    await _proven(world)
    await _reopened(world)
    if why != "no date":
        silent = why == "silent since the listing"
        await _record_of(world, sent=LAST if why == "failed check" else None, contact=START - DAY if silent else LAST)
    if why == "silent since the listing":
        await _checked(world, START + 2 * DAY)
    elif why == "old check":
        await _checked(world, START - DAY)
    elif why == "failed check":
        await _checked(world, START + 3 * DAY, result="failed", evidence_type="exposure")
    elif why == "another device":
        await _checked(world, START + 2 * DAY, running_versions=[{"asset": "mac-zz", "product": "x", "version": "1"}])
    assert await _undo(world) == 0 and await _is_open(world) and await world.state() == "new"


async def test_a_close_that_was_no_source_close_is_left(world: World) -> None:
    await _proven(world)
    await _reopened(world)
    await _record_of(world, sent=LAST)
    closed = CtemCaseEvent.kind == "issue_closed"
    await world.session.execute(update(CtemCaseEvent).where(closed).values(reason="asset archived"))
    await world.session.commit()
    assert await _undo(world) == 0 and await _is_open(world)


async def test_a_case_that_stayed_resolved_gets_its_issue_closed_and_no_state_event(world: World) -> None:
    case_id = await _proven(world)
    said = {"actor": "agent-1", "kind": "state", "to_value": "resolved"}
    world.session.add(CtemCaseEvent(case_id=case_id, at=datetime.now(UTC), **said))
    await world.session.commit()
    await _reopened(world)
    await _record_of(world, sent=LAST)
    before = await _events(world, "state")
    assert await world.state() == "resolved" and await _undo(world) == 1
    assert not await _is_open(world) and await world.state() == "resolved" and await _events(world, "state") == before


@pytest.mark.parametrize("left", ["another issue open", "a person acted"])
async def test_a_case_with_something_left_keeps_its_state(world: World, left: str) -> None:
    case_id = await _proven(world)
    await _reopened(world)
    await _record_of(world, sent=LAST)
    if left == "a person acted":
        person = await _make_user(world.session, email="person@example.com")
        said = {"actor": str(person.id), "kind": "note", "reason": "on it"}
        world.session.add(CtemCaseEvent(case_id=case_id, at=datetime.now(UTC), **said))
    else:
        world.session.add(CtemCaseIssue(case_id=case_id, source="github", external_id="o/r#1", open=True))
    await world.session.commit()
    assert await _undo(world) == 1 and not await _is_open(world) and await world.state() == "new"


async def test_a_person_who_reopened_the_case_after_the_close_is_not_overruled(world: World) -> None:
    await _proven(world)
    person = str((await _make_user(world.session, email="person@example.com")).id)
    world.session.add(transition(await _case(world), "analyzing", datetime.now(UTC), actor=person, reason="there"))
    await world.session.commit()
    await _reopened(world)
    await _record_of(world, sent=LAST)
    assert await _undo(world) == 0 and await _is_open(world) and await world.state() == "analyzing"


async def test_the_cards_of_the_wrong_reopening_end_with_it(world: World) -> None:
    case_id = await _proven(world)
    await _reopened(world)
    await _record_of(world, sent=LAST)
    user = await _make_user(world.session, email="owner@example.com")
    card = WorkItem(
        user_id=user.id, title="Decide", status="open", needs_human=True, correlation_key=f"ctem:remediation:{case_id}"
    )
    world.session.add(card)
    await world.session.commit()
    assert await _undo(world) == 1 and await world.state() == "resolved"
    await world.session.refresh(card)
    assert (card.status, card.needs_human) == ("cancelled", False)


async def test_an_accepted_risk_the_wrong_reopening_restored_ends_again(world: World) -> None:
    await _listed(world)
    owner = await _make_user(world.session, email="owner@example.com")
    accepted = {"owner_user_id": owner.id, "accepted_reason": "kept", "accepted_until": datetime.now(UTC) + 90 * DAY}
    since = datetime.now(UTC)
    await world.session.execute(update(CtemCase).values(state="accepted_risk", state_since=since, **accepted))
    await fill_cases(world.session, now=since)
    await world.session.commit()
    await world.read(START + DAY, [_record()], _activity("Active", START + DAY))
    await _seen(world)
    await world.read(START + 2 * DAY, [], _activity("Active", START + 2 * DAY))
    assert await world.state() == "resolved"
    await _reopened(world)
    assert await world.state() == "accepted_risk"
    await _record_of(world, sent=LAST)
    assert await _undo(world) == 1 and await world.state() == "resolved"
    [entry] = (await world.session.execute(select(CtemAcceptedRisk))).scalars()
    assert entry.ended_at is not None


async def test_the_step_reads_every_case_once_and_leaves_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager

    from app.core import database

    await _proven(world)
    await _reopened(world)
    await _record_of(world, sent=LAST)
    world.session.add(CtemCase(organization_id=world.org, title="Other", remediation_kind="patch", keys=["o"]))
    await world.session.commit()

    @asynccontextmanager
    async def session() -> Any:
        yield world.session

    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(silent_reopening_undo, "BATCH", 1)
    assert await silent_reopening_undo.run_repair() == {"read": 1, "closed": 1, "failed": 0}
    assert await silent_reopening_undo.run_repair() == {"read": 0, "closed": 0, "failed": 0}


def test_the_reason_of_a_reopening_on_silence_is_known_again() -> None:
    note = source_reopen._UNPROVEN.format(provider="defender", key="m1:" + "x" * 400)[:300]
    assert source_reopen.reopened_unproven(note) and not source_reopen.reopened_unproven("reopened: listed again")
    assert not source_reopen.reopened_unproven(None)
