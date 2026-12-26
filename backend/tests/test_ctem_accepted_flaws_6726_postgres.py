# SPDX-License-Identifier: Apache-2.0

"""#6726 on PostgreSQL: an accepted case takes no flaw its acceptance does not cover, by a recompute or a merge."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, update

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.user import User
from app.services import ctem_case_loop as loop
from app.services import ctem_cases as rules
from app.services import ctem_cases_store as store
from app.services import ctem_scope_gate_store as gate_store
from app.services.ctem_decision_devices import COVERED_KIND, FLAWS_ISSUE, accepted_flaws
from tests import test_ctem_decision_devices_6703_postgres as devices
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

A, B, C = base.CVE, base.OTHER, "CVE-2026-1003"
NOW = base.NOW
UNTIL = NOW + timedelta(days=90)
world = base.world


@pytest.fixture(autouse=True)
def _gate(monkeypatch: pytest.MonkeyPatch) -> None:
    async def evaluate(_db: Any, row: CtemSignal, **_: Any) -> None:
        row.state = "confirmed"
        row.decision = {"outcome": "case", "state": "confirmed"}

    monkeypatch.setattr(gate_store, "evaluate", evaluate)


def _issue(ext: str, cve: str, cvss: float = 5.0) -> rules.SourceIssue:
    return rules.SourceIssue(
        source="opencti", external_id=ext, name=cve, cve=cve, product="Tomcat", vendor="Apache",
        fixed_version="9.0.98", cvss=cvss,
    )  # fmt: skip


ONE, TWO = _issue("a", A), _issue("b", B, 9.8)


async def _recompute(world: Any, *issues: rules.SourceIssue, days: float = 1, closed: tuple[str, ...] = ()) -> Any:
    async with world.sessions() as session:
        counts = await store.apply_recompute(
            session,
            organization_id=world.org,
            vertical="cyber",
            issues=issues,
            closed=closed,
            now=NOW + timedelta(days=days),
            checkpoint=session.commit,
        )
        await session.commit()
        return counts


async def _accept(world: Any, *issues: rules.SourceIssue, recorded: bool = True) -> uuid.UUID:
    """The case a recompute opened on *issues*, accepted by a person; *recorded* off: before #6726."""
    await _recompute(world, *issues, days=-1)
    async with world.sessions() as session:
        owner = User(email=f"{uuid.uuid4().hex}@example.com", full_name="Owner")
        session.add(owner)
        case = (await session.execute(select(CtemCase))).scalar_one()
        await session.flush()
        await store.update_case(
            session, case, actor=str(owner.id), actor_kind="user", state="accepted_risk", owner_user_id=owner.id,
            reason="compensating control", accepted_until=UNTIL, now=NOW,
        )  # fmt: skip
        if not recorded:
            await session.flush()
            await session.execute(delete(CtemCaseEvent).where(CtemCaseEvent.kind == COVERED_KIND))
        await session.commit()
        held: uuid.UUID = case.id
        return held


async def _members(world: Any) -> dict[uuid.UUID, dict[str, bool]]:
    async with world.sessions() as session:
        out: dict[uuid.UUID, dict[str, bool]] = {c: {} for c in (await session.execute(select(CtemCase.id))).scalars()}
        for row in (await session.execute(select(CtemCaseIssue))).scalars():
            if row.source != "signal":
                out[row.case_id][f"{row.source}:{row.external_id}"] = row.open
        return out


async def _case(world: Any, case_id: uuid.UUID) -> CtemCase:
    async with world.sessions() as session:
        case: CtemCase | None = await session.get(CtemCase, case_id)
        assert case is not None
        return case


async def _wrongly_joined(world: Any, case_id: uuid.UUID, *, is_open: bool) -> uuid.UUID:
    """TWO under the accepted case, as a recompute before #6726 left it."""
    async with world.sessions() as session:
        at = NOW + timedelta(hours=1)
        signal = world.signal(cve=B, case_id=case_id, state="case_opened", evidence={"source_issue": TWO.member_id})
        session.add(signal)
        await session.flush()
        for source, ref, kind in (("opencti", "b", "issue_added"), ("signal", str(signal.id), "signal")):
            session.add(CtemCaseIssue(case_id=case_id, source=source, external_id=ref, open=is_open))
            session.add(CtemCaseEvent(case_id=case_id, actor="system", kind=kind, issue=f"{source}:{ref}", at=at))
        await session.commit()
        held: uuid.UUID = signal.id
        return held


# ── the recompute ───────────────────────────────────────────────────────


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "from the history"])
async def test_a_new_flaw_opens_a_case_of_its_own_and_stays_there(world: Any, recorded: bool) -> None:
    accepted = await _accept(world, ONE, recorded=recorded)
    before = await _case(world, accepted)
    for days in (1, 2, 3):
        await _recompute(world, ONE, TWO, days=days)
        members = await _members(world)
        assert members.pop(accepted) == {"opencti:a": True}
        assert list(members.values()) == [{"opencti:b": True}]
    after = await _case(world, accepted)
    assert (after.state, after.accepted_until, after.title) == ("accepted_risk", UNTIL, before.title)
    # Point 6: the flaw that is not its own raises neither its severity nor its SLA.
    assert (after.severity, after.sla_due_at) == (before.severity, before.sla_due_at)


async def test_a_covered_flaw_that_closes_and_comes_back_stays_accepted(world: Any) -> None:
    accepted = await _accept(world, ONE)
    await _recompute(world, closed=("opencti:a",))
    assert await _members(world) == {accepted: {"opencti:a": False}}
    await _recompute(world, ONE, days=2)
    assert await _members(world) == {accepted: {"opencti:a": True}}
    assert (await _case(world, accepted)).state == "accepted_risk"


async def test_a_flaw_that_joined_earlier_and_comes_back_goes_to_the_gate(world: Any) -> None:
    accepted = await _accept(world, ONE)
    signal = await _wrongly_joined(world, accepted, is_open=False)
    await _recompute(world, ONE, TWO)
    members = await _members(world)
    assert members.pop(accepted) == {"opencti:a": True, "opencti:b": False}
    assert list(members.values()) == [{"opencti:b": True}]
    async with world.sessions() as session:
        moved = await session.get(CtemSignal, signal)
        assert moved is not None and moved.case_id != accepted


async def test_an_open_flaw_that_joined_earlier_leaves_once_and_the_history_says_so(world: Any) -> None:
    accepted = await _accept(world, ONE, recorded=False)
    await _wrongly_joined(world, accepted, is_open=True)
    for days in (1, 2):
        await _recompute(world, ONE, TWO, days=days)
        members = await _members(world)
        assert members.pop(accepted) == {"opencti:a": True}
        assert list(members.values()) == [{"opencti:b": True}]
        note = CtemCaseEvent.reason == f"{B}: {store.LEFT_NOTE}"
        assert await world.count(CtemCaseEvent, CtemCaseEvent.case_id == accepted, note) == 1
    assert (await _case(world, accepted)).state == "accepted_risk"


async def test_the_flaws_that_leave_are_bounded_and_the_next_run_takes_the_rest(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted = await _accept(world, ONE)
    await _wrongly_joined(world, accepted, is_open=True)
    monkeypatch.setattr(store, "LEAVE_MAX", 0)
    await _recompute(world, ONE, TWO)
    assert await _members(world) == {accepted: {"opencti:a": True, "opencti:b": True}}
    monkeypatch.setattr(store, "LEAVE_MAX", 1)
    await _recompute(world, ONE, TWO, days=2)
    assert (await _members(world))[accepted] == {"opencti:a": True}


async def test_an_acceptance_that_ended_takes_the_flaws_of_its_key_again(world: Any) -> None:
    accepted = await _accept(world, ONE)
    async with world.sessions() as session:
        assert await store.expire_acceptances(session, now=UNTIL + timedelta(days=1)) == 1
        await session.commit()
    await _recompute(world, ONE, TWO, days=92)
    assert await _members(world) == {accepted: {"opencti:a": True, "opencti:b": True}}


# ── the record of the decision ──────────────────────────────────────────


async def test_a_new_end_date_accepts_no_new_flaw(world: Any) -> None:
    accepted = await _accept(world, ONE)
    await _wrongly_joined(world, accepted, is_open=True)
    async with world.sessions() as session:
        case = await session.get(CtemCase, accepted)
        await store.update_case(
            session, case, actor=str(case.owner_user_id), actor_kind="user", state="accepted_risk",
            reason="renewed", accepted_until=NOW + timedelta(days=80), now=NOW + timedelta(days=5),
            acceptance_answered=True,
        )  # fmt: skip
        await session.commit()
        marks = select(CtemCaseEvent).where(CtemCaseEvent.kind == COVERED_KIND, CtemCaseEvent.issue == FLAWS_ISSUE)
        [mark] = (await session.execute(marks)).scalars().all()
        assert json.loads(mark.evidence or "")["cves"] == [A] and mark.to_value
        assert (await accepted_flaws(session, [case]))[accepted].cves == {A}


async def test_a_cve_recorded_on_an_accepted_case_is_not_accepted(world: Any) -> None:
    """``update_ctem_case(cves=[...])`` writes a ``cve_record`` event: it names a CVE, it accepts none."""
    accepted = await _accept(world, ONE, recorded=False)
    async with world.sessions() as session:
        case = await session.get(CtemCase, accepted)
        at = NOW + timedelta(hours=1)
        assert loop.record_mapped_cves(session, case, [{"cve": B}], actor="agent", history=[], now=at) == [B]
        await session.commit()
        assert (await accepted_flaws(session, [case]))[accepted].cves == {A}
    await _recompute(world, ONE, TWO)
    assert (await _members(world))[accepted] == {"opencti:a": True}


async def test_a_signal_joins_an_accepted_case_only_on_a_covered_flaw(world: Any) -> None:
    accepted = await _accept(world, ONE)
    async with world.sessions() as session:
        case = await session.get(CtemCase, accepted)
        same, other = world.signal(cve=A), world.signal(cve=B)
        session.add_all([same, other])
        await session.flush()
        assert await loop.join_case(session, same, case, now=NOW) is True
        assert await loop.join_case(session, other, case, now=NOW) is False and other.case_id is None


async def test_a_held_signal_never_joins_an_accepted_case(world: Any) -> None:
    await _accept(world, ONE)
    held = {"outcome": "watchlist", "state": "watchlist", "reason_code": "score_missing"}
    fix = {"key": "upgrade:apache/tomcat@9.0.98", "kind": "upgrade", "title": "Upgrade", "fixed_version": "9.0.98"}
    async with world.sessions() as session:
        signal = world.signal(cve=B, state="watchlist", decision=held, evidence={"case_fix": fix})
        session.add(signal)
        await session.flush()
        assert await loop.join_held_signal(session, signal, now=NOW) is None and signal.case_id is None


async def test_a_cve_key_taken_by_a_merge_after_the_acceptance_holds_no_signal(world: Any) -> None:
    accepted = await devices._accept(world, "srv-a")
    key = f"patch:vulnerability/{B.lower()}"
    async with world.sessions() as session:
        case = await session.get(CtemCase, accepted)
        case.keys = [*case.keys, key]
        session.add(CtemCaseEvent(case_id=accepted, actor="agent", kind="merge", to_value=key, at=NOW))
        await session.commit()
    assert await world.open(world.signal("srv-a")) is None
    opened = await world.open(world.signal("srv-a", cve=B))
    assert opened is not None and opened.id != accepted


# ── a merge into an accepted case ───────────────────────────────────────


async def _duplicate(world: Any, cve: str, *hosts: str, is_open: bool = True) -> uuid.UUID:
    """An open case with one signal on *cve* naming *hosts*."""
    async with world.sessions() as session:
        case = CtemCase(
            organization_id=world.org, vertical="cyber", title=f"Patch {cve}", remediation_kind="patch",
            keys=[f"patch:vulnerability/{cve.lower()}"], state="new", state_since=NOW,
        )  # fmt: skip
        session.add(case)
        await session.flush()
        signal = world.signal(*hosts, cve=cve, case_id=case.id, state="case_opened")
        session.add(signal)
        await session.flush()
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=is_open))
        await session.commit()
        return case.id


async def _merge(world: Any, target: uuid.UUID, *others: uuid.UUID) -> None:
    async with world.sessions() as session:
        await store.merge_cases(
            session, organization_id=world.org, vertical="cyber", target_id=target, source_ids=others,
            actor="agent", now=NOW,
        )  # fmt: skip
        await session.commit()


@pytest.mark.parametrize(
    ("cve", "host", "named"), [(B, "srv-a", B), (A, "lap-c", "lap-c")], ids=["another flaw", "another device"]
)
async def test_a_merge_the_acceptance_does_not_cover_is_refused(world: Any, cve: str, host: str, named: str) -> None:
    accepted = await devices._accept(world, "srv-a")
    other = await _duplicate(world, cve, host)
    with pytest.raises(rules.CaseRuleError, match=named):
        await _merge(world, accepted, other)
    assert await world.count(CtemCase) == 2
    assert (await _case(world, accepted)).keys == [f"patch:vulnerability/{A.lower()}"]


async def test_a_duplicate_on_the_accepted_devices_and_a_closed_flaw_still_merge(world: Any) -> None:
    accepted = await devices._accept(world, "srv-a")
    await _merge(
        world, accepted, await _duplicate(world, A, "SRV-A"), await _duplicate(world, C, "lap-d", is_open=False)
    )
    assert await world.count(CtemCase) == 1 and (await _case(world, accepted)).state == "accepted_risk"


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "from the history"])
async def test_a_flaw_its_source_closed_still_merges(world: Any, recorded: bool) -> None:
    """The signal's own row stays open when the source closes the issue: the issue says it."""
    accepted = await _accept(world, ONE, recorded=recorded)
    await _recompute(world, ONE, TWO)
    [other] = [case for case in await _members(world) if case != accepted]
    async with world.sessions() as session:
        # The merged case is older than the acceptance: its events move with their own times.
        older = update(CtemCaseEvent).where(CtemCaseEvent.case_id == other).values(at=NOW - timedelta(days=3))
        await session.execute(older)
        await session.commit()
    with pytest.raises(rules.CaseRuleError, match=B):
        await _merge(world, accepted, other)
    await _recompute(world, ONE, days=2, closed=("opencti:b",))
    await _merge(world, accepted, other)
    assert await _members(world) == {accepted: {"opencti:a": True, "opencti:b": False}}
    # Merged closed, it was never accepted: it goes to the gate when its source lists it again.
    await _recompute(world, ONE, TWO, days=3)
    assert (await _members(world))[accepted] == {"opencti:a": True, "opencti:b": False}
    assert await world.count(CtemCase) == 2


@pytest.mark.parametrize(
    ("cve", "said"),
    [(B, B), (A, None), (None, "open issues that name no flaw .1.")],
    ids=["other", "covered", "no signal"],
)
async def test_an_open_issue_is_judged_on_its_signal_wherever_it_is(
    world: Any, cve: str | None, said: str | None
) -> None:
    """The signal of a member may be in no case: it still names the flaw, never its internal id."""
    accepted = await devices._accept(world, "srv-a")
    other = await _duplicate(world, A, "srv-a")
    async with world.sessions() as session:
        session.add(CtemCaseIssue(case_id=other, source="opencti", external_id="late", open=True))
        if cve:
            loose = world.signal("srv-a", cve=cve, evidence={"source_issue": "opencti:late"})
            loose.source_provider, loose.source_external_id = "opencti", "late"
            session.add(loose)
        await session.commit()
    if said is None:
        await _merge(world, accepted, other)
        return
    with pytest.raises(rules.CaseRuleError, match=said) as refused:
        await _merge(world, accepted, other)
    assert "opencti:late" not in str(refused.value)


async def test_a_merge_waits_for_the_inventory(world: Any) -> None:
    accepted, other = await devices._accept(world, "srv-a"), await _duplicate(world, A, "lap-c")
    world.unreadable = True
    with pytest.raises(rules.CaseRuleError, match="inventory"):
        await _merge(world, accepted, other)


async def test_any_flaw_merges_into_an_open_case(world: Any) -> None:
    await _merge(world, await _duplicate(world, A, "srv-a"), await _duplicate(world, B, "lap-c"))
    assert await world.count(CtemCase) == 1


async def test_an_automatic_fold_the_acceptance_refuses_is_skipped(world: Any) -> None:
    accepted, other = await devices._accept(world, "srv-a"), await _duplicate(world, B, "lap-c")
    async with world.sessions() as session:
        survivor, folded = await session.get(CtemCase, accepted), await session.get(CtemCase, other)
        assert not await loop._fold_keeping_urgency(session, world.org, "cyber", survivor, [folded], "same fix", NOW)
        await session.commit()
    assert await world.count(CtemCase) == 2
