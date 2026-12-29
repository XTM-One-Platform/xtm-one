# SPDX-License-Identifier: Apache-2.0

"""#6841 on PostgreSQL: a case accepted as a risk resolves once all it covers is proven fixed, and only then."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.user import User
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import acceptance_close, case_open, member_close, member_reopen, validation_record
from app.services.ctem.cases import case_unaffected_close as unaffected
from app.services.ctem.cases import cases_store as store
from app.services.ctem.risks import accepted_risk_fixed as fixed
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.scoping import acceptance_restore, open_cases
from app.services.ctem.scoping.acceptance_fill import fill_cases
from app.services.ctem.scoping.scoped_join import JOINED_SCOPED_CASE_CODE
from app.services.exposure_findings import mark_fixed_at_source
from tests import test_ctem_accepted_flaws_6726_postgres as issues
from tests import test_ctem_settled_devices_6685_postgres as base
from tests import test_ctem_unaffected_close_hold_6661_postgres as inventory

pytestmark = pytest.mark.integration

CVE, OTHER, NOW = base.CVE, base.OTHER, base.NOW
UNTIL = NOW + timedelta(days=90)
SOURCE = "scanner"
world = base.world
_gate = issues._gate


def _at(days: float) -> datetime:
    return NOW + timedelta(days=days)


class _Risk:
    """One accepted patch case; each finding is a ``(external id, host, CVE)``."""

    def __init__(self, world: Any) -> None:
        self.world = world
        self.case_id = uuid.UUID(int=0)

    async def finding(self, session: Any, ext: str, host: str, cve: str = CVE) -> None:
        """The finding behind a signal; each source record of a host is a record of its own."""
        session.add(
            ExposureFinding(
                organization_id=self.world.org, source_provider=SOURCE, asset_key=f"{host}/{ext}", main_value=host,
                finding_key=cve, kind="vulnerability", external_id=ext, state="open",
                first_seen_at=_at(-5), last_seen_at=_at(-1),
            )
        )  # fmt: skip

    async def accept(self, *found: tuple[str, ...], stored: bool = True, **case: Any) -> _Risk:
        async with self.world.sessions() as session:
            owner = User(email=f"{uuid.uuid4().hex}@example.com", full_name="Owner")
            session.add(owner)
            await session.flush()
            values = {
                "organization_id": self.world.org, "vertical": "cyber", "title": "Patch", "remediation_kind": "patch",
                "keys": sorted({f"patch:vulnerability/{(f[2] if len(f) > 2 else CVE).lower()}" for f in found}),
                "state": "accepted_risk", "state_since": _at(-2), "accepted_until": UNTIL,
                "accepted_reason": "compensating control", "owner_user_id": owner.id,
            }  # fmt: skip
            row = CtemCase(**{**values, **case})
            session.add(row)
            await session.flush()
            self.case_id, self.owner = row.id, str(owner.id)
            for ext, host, *cve in found:
                name = cve[0] if cve else CVE
                signal = self.world.signal(
                    host, cve=name, source_provider=SOURCE, source_external_id=ext, case_id=row.id, state="case_opened"
                )
                session.add(signal)
                await session.flush()
                session.add(CtemCaseIssue(case_id=row.id, source="signal", external_id=str(signal.id), open=True))
                if stored:
                    await self.finding(session, ext, host, name)
            await fill_cases(session, now=NOW)
            await session.commit()
        return self

    async def close(self, ext: str, days: float = 1, note: str | None = None) -> None:
        """The source closed its object, as its listener writes it: the members, then the finding."""
        async with self.world.sessions() as session:
            args = {"organization_id": self.world.org, "provider": SOURCE}
            await member_close.close_signal_members(session, external_id=ext, now=_at(days), note=note, **args)
            await mark_fixed_at_source(session, external_ids=[ext], now=_at(days), **args)
            await session.commit()

    async def back(self, ext: str, days: float, **evidence: Any) -> None:
        """The source lists its object again."""
        async with self.world.sessions() as session:
            found = await session.execute(select(ExposureFinding).where(ExposureFinding.external_id == ext))
            for row in found.scalars():
                row.state, row.last_seen_at = "open", _at(days)
            signals = await session.execute(select(CtemSignal).where(CtemSignal.source_external_id == ext))
            for signal in signals.scalars():
                signal.evidence = {**signal.evidence, **evidence}
            await member_reopen.reopen_signal_members(
                session, organization_id=self.world.org, provider=SOURCE, external_id=ext, now=_at(days),
                source_closed_only=True,
            )  # fmt: skip
            await session.commit()

    async def sweep(self, days: float) -> int:
        async with self.world.sessions() as session:
            done = await acceptance_close.close_fixed_acceptances(session, now=_at(days))
            await session.commit()
            return done

    async def expire(self) -> None:
        async with self.world.sessions() as session:
            await store.expire_acceptances(session, now=_at(91))
            await ledger.settle(session, now=_at(91))
            await session.commit()

    async def case(self) -> CtemCase:
        async with self.world.sessions() as session:
            case: CtemCase | None = await session.get(CtemCase, self.case_id)
            assert case is not None
            return case

    async def entries(self) -> list[CtemAcceptedRisk]:
        async with self.world.sessions() as session:
            query = select(CtemAcceptedRisk).where(CtemAcceptedRisk.case_id == self.case_id)
            return list((await session.execute(query)).scalars())

    async def state(self) -> tuple[str, str | None, bool]:
        """The state of the case, how it was resolved, and whether its accepted risk is in force."""
        case, [entry] = await self.case(), await self.entries()
        return case.state, case.resolution_kind, entry.ended_at is None

    async def event(self, kind: str, days: float, actor: str = "system", **values: Any) -> None:
        async with self.world.sessions() as session:
            session.add(CtemCaseEvent(case_id=self.case_id, actor=actor, kind=kind, at=_at(days), **values))
            await session.commit()

    async def events(self) -> int:
        return int(await self.world.count(CtemCaseEvent, CtemCaseEvent.case_id == self.case_id))

    async def as_before(self, days: float = 1, *, evidence: str | None = None, reason: str | None = None) -> None:
        """Every member closed while the case stayed accepted, as an earlier build left it."""
        async with self.world.sessions() as session:
            for member in (await session.execute(select(CtemCaseIssue))).scalars():
                member.open = False
                session.add(
                    CtemCaseEvent(
                        case_id=self.case_id, actor="system", kind="issue_closed", at=_at(days), evidence=evidence,
                        issue=f"signal:{member.external_id}", reason=reason or f"closed at source: {SOURCE}",
                    )
                )  # fmt: skip
            for row in (await session.execute(select(ExposureFinding))).scalars():
                row.state, row.fixed_at = "fixed", _at(days)
            await session.commit()


@pytest.fixture
def risk(world: Any) -> _Risk:
    return _Risk(world)


OPEN = ("accepted_risk", None, True)
DONE = ("resolved", "fixed", False)


# ── the source closes everything ────────────────────────────────────────


async def test_the_source_closes_the_only_finding(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    await risk.close("f1")
    assert await risk.state() == DONE
    [entry] = await risk.entries()
    assert (entry.ended_at, entry.expires_at) == (_at(1), UNTIL)
    last = entry.history[-1]
    assert (last["change"], last["actor"]) == ("ended", "system") and last["reason"].startswith("fixed: ")
    case = await risk.case()
    assert (case.accepted_until, case.accepted_reason) == (None, None)


async def test_two_devices_resolve_only_with_the_second(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"), ("f2", "lap-c"))
    await risk.close("f1")
    assert await risk.state() == OPEN
    await risk.close("f2", 2)
    assert await risk.state() == DONE


async def test_an_entry_of_several_flaws_ends_with_the_last(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"), ("f2", "srv-a", OTHER))
    await risk.close("f1")
    assert await risk.state() == OPEN
    await risk.close("f2", 2)
    assert await risk.state() == DONE


async def test_versions_still_below_the_fix_keep_it(risk: _Risk, monkeypatch: pytest.MonkeyPatch) -> None:
    async def running(*_: Any, **__: Any) -> dict[str, Any]:
        return {"assets_below_fixed": 1}

    await risk.accept(("f1", "srv-a"))
    monkeypatch.setattr(versions, "for_case", running)
    await risk.close("f1")
    assert await risk.sweep(2) == 0 and await risk.state() == OPEN


async def test_versions_that_cannot_be_read_keep_it(risk: _Risk, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unread(*_: Any, **__: Any) -> None:
        raise RuntimeError("inventory down")

    await risk.accept(("f1", "srv-a"))
    monkeypatch.setattr(versions, "for_case", unread)
    await risk.close("f1")
    assert await risk.state() == OPEN


async def _held(risk: _Risk, ext: str, host: str) -> uuid.UUID:
    """A second sighting of the accepted flaw, kept off every case by the entry."""
    signal = risk.world.signal(host, source_provider=SOURCE, source_external_id=ext)
    assert await risk.world.open(signal) is None and signal.state == "watchlist"
    async with risk.world.sessions() as session:
        await risk.finding(session, ext, host)
        await session.commit()
    held: uuid.UUID = signal.id
    return held


async def test_a_signal_the_entry_holds_open_at_its_source_keeps_it(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    await _held(risk, "f9", "srv-a")
    await risk.close("f1")
    assert await risk.state() == OPEN
    await risk.close("f9", 2)
    assert await risk.sweep(3) == 1 and await risk.state() == DONE


async def test_the_same_flaw_another_entry_holds_elsewhere_does_not_keep_it(risk: _Risk, world: Any) -> None:
    await risk.accept(("f1", "srv-a"))
    other = await _Risk(world).accept(("f2", "lap-c"))
    await _held(risk, "f9", "lap-c")
    await risk.close("f1")
    assert await risk.state() == DONE and await other.state() == OPEN


async def test_a_held_signal_of_a_fixed_flaw_opens_nothing_until_it_returns(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    signal = await _held(risk, "f9", "srv-a")
    await risk.close("f9")
    await risk.close("f1", 2)
    assert await risk.state() == DONE
    day = 86400.0
    await risk.world.recheck(3 * day)
    assert await risk.world.count(CtemCase) == 1
    await risk.world.recheck(4 * day)
    await risk.back("f9", 5)
    await risk.sweep(6)
    await risk.world.recheck(7 * day)
    async with risk.world.sessions() as session:
        again = await session.get(CtemSignal, signal)
        if again.state == "confirmed":
            await case_open.open_from_signal(session, again, now=_at(7))
            await session.commit()
    assert await risk.state() == OPEN and await risk.world.count(CtemCase) == 1


# ── what proves nothing ─────────────────────────────────────────────────


async def test_a_held_finding_of_a_silent_device_keeps_it(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    await risk.as_before()
    async with risk.world.sessions() as session:
        row = (await session.execute(select(ExposureFinding))).scalar_one()
        row.state, row.held_at, row.silent_since = "open", _at(1), _at(-30)
        await session.commit()
    assert await risk.sweep(2) == 0 and await risk.state() == OPEN


@pytest.mark.parametrize(
    "close",
    [
        {"evidence": "asset archived", "reason": "asset archived: srv-a"},
        {"reason": "asset archived: acme/portal (archived), alert 4"},
        {"reason": "replaced by a newer reading"},
        {"evidence": unaffected.EVIDENCE, "reason": f"{unaffected.EVIDENCE}: 1 stale"},
    ],
)
async def test_a_member_closed_without_a_proof_keeps_it(risk: _Risk, close: dict[str, str]) -> None:
    await risk.accept(("f1", "srv-a"))
    await risk.as_before(**close)
    assert await risk.sweep(2) == 0 and await risk.state() == OPEN


async def test_a_member_a_person_closed_keeps_it(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    await risk.as_before()
    async with risk.world.sessions() as session:
        event = (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.kind == "issue_closed"))).scalar_one()
        event.actor = risk.owner
        await session.commit()
    assert await risk.sweep(2) == 0 and await risk.state() == OPEN


async def test_a_close_that_wrote_its_own_evidence_is_a_proof(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    await risk.close("f1", note="the manifest pins 1.4.0 at 0a1b2c3")
    assert await risk.state() == DONE


# ── the flaw comes back ─────────────────────────────────────────────────


async def test_a_source_that_lists_the_flaw_again_two_days_later(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    before = [e.id for e in await risk.entries()]
    await risk.close("f1")
    await risk.back("f1", 3)
    assert await risk.state() == OPEN
    case, [entry] = await risk.case(), await risk.entries()
    assert [entry.id] == before and entry.expires_at == UNTIL and entry.recheck_at == UNTIL
    assert (case.accepted_until, case.accepted_reason) == (UNTIL, "compensating control")
    assert entry.history[-1]["reason"] == fixed.RESTORED
    # Fixed for good: the same source reference proves it again.
    await risk.close("f1", 5)
    assert await risk.state() == DONE


@pytest.mark.parametrize(
    ("days", "evidence"),
    [
        pytest.param(3, {"kev": True}, id="known exploited, on an entry that says it was not"),
        pytest.param(91, {}, id="after the end date"),
    ],
)
async def test_a_flaw_that_comes_back_worse_or_late_reopens(risk: _Risk, days: float, evidence: Any) -> None:
    await risk.accept(("f1", "srv-a"))
    [entry] = await risk.entries()
    assert entry.facts["kev"] is False
    await risk.close("f1")
    await risk.back("f1", days, **evidence)
    state, _, in_force = await risk.state()
    assert state in OPEN_STATES and not in_force


async def test_an_entry_a_person_ended_is_not_restored(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    await risk.close("f1")
    async with risk.world.sessions() as session:
        entry = (await session.execute(select(CtemAcceptedRisk))).scalar_one()
        entry.history = [*entry.history[:-1], {**entry.history[-1], "actor": risk.owner}]
        await session.commit()
    await risk.back("f1", 3)
    state, _, in_force = await risk.state()
    assert state in OPEN_STATES and not in_force


async def test_a_new_sighting_of_the_fixed_flaw_is_held_again(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    async with risk.world.sessions() as session:
        await member_close.close_signal_members(
            session, organization_id=risk.world.org, provider=SOURCE, external_id="f1", now=NOW - timedelta(hours=1)
        )
        await session.commit()
    assert (await risk.state())[0] == "resolved"
    assert await risk.world.open(risk.world.signal("lap-c")) is not None
    signal = risk.world.signal("srv-a", source_provider=SOURCE, source_external_id="f2")
    assert await risk.world.open(signal) is None and signal.state == "watchlist"
    assert await risk.state() == OPEN


async def test_a_source_issue_that_closes_resolves_and_comes_back(world: Any) -> None:
    accepted = await issues._accept(world, issues.ONE)
    await issues._recompute(world, closed=("opencti:a",))
    case = await issues._case(world, accepted)
    assert (case.state, case.resolution_kind) == ("resolved", "closed_at_source")
    await issues._recompute(world, issues.ONE, days=2)
    case = await issues._case(world, accepted)
    assert (case.state, case.accepted_until) == ("accepted_risk", UNTIL)


# ── the end date, and the cases an earlier build left ───────────────────


async def test_the_end_date_with_nothing_open_resolves(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    await risk.as_before()
    await risk.expire()
    assert await risk.state() == DONE


async def test_the_end_date_with_a_finding_open_reopens(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    await risk.expire()
    assert (await risk.state())[0] == "new"


async def test_an_accepted_case_with_all_closed_resolves_once(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"), ("f2", "lap-c"))
    await risk.as_before()
    before = await risk.events()
    assert await risk.sweep(2) == 1
    assert await risk.state() == DONE and await risk.events() > before
    after = await risk.events()
    assert await risk.sweep(3) == 0 and await risk.events() == after


async def _expired_earlier(risk: _Risk) -> None:
    """A case an earlier build sent back to New at its end date with nothing open."""
    await risk.accept(("f1", "srv-a"))
    await risk.as_before()
    async with risk.world.sessions() as session:
        case = await session.get(CtemCase, risk.case_id)
        session.add(
            CtemCaseEvent(
                case_id=case.id, actor="system", kind="state", from_value="accepted_risk", to_value="new",
                reason="accepted risk expired", at=_at(91),
            )
        )  # fmt: skip
        case.state, case.state_since = "new", _at(91)
        await ledger.settle(session, now=_at(91))
        await session.commit()


async def test_a_case_back_in_new_by_its_expiry_resolves(risk: _Risk) -> None:
    await _expired_earlier(risk)
    assert await risk.sweep(92) == 1 and (await risk.state())[0] == "resolved"


async def test_a_case_a_person_reopened_or_worked_on_is_left_alone(risk: _Risk) -> None:
    await _expired_earlier(risk)
    await risk.event("note", 92, risk.owner, reason="looking at it")
    assert await risk.sweep(93) == 0 and (await risk.state())[0] == "new"


async def test_a_case_a_person_moved_to_new_is_left_alone(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"))
    await risk.as_before()
    async with risk.world.sessions() as session:
        case = await session.get(CtemCase, risk.case_id)
        await store.update_case(session, case, actor=risk.owner, actor_kind="user", state="new", now=_at(2))
        await session.commit()
    before = await risk.events()
    assert await risk.sweep(3) == 0 and await risk.events() == before
    assert (await risk.state())[0] == "new"


# ── a check ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("conclusive", "expected"), [(False, "accepted_risk"), (True, "resolved")])
async def test_a_check_resolves_only_when_conclusive(risk: _Risk, conclusive: bool, expected: str) -> None:
    await risk.accept(("f1", "srv-a"), stored=False, validation_plan=True, remediation_kind="restore_control")
    async with risk.world.sessions() as session:
        case = await open_cases.locked_case(session, risk.case_id)
        await validation_record.record_validation(
            session, case, provider="openaev", kind="simulation", ref="run-1", result="passed",
            conclusive=conclusive, now=_at(1),
        )  # fmt: skip
        await session.commit()
    state, _, in_force = await risk.state()
    assert (state, in_force) == (expected, expected == "accepted_risk")


async def test_a_check_proves_nothing_over_a_finding_its_source_still_lists(risk: _Risk) -> None:
    await risk.accept(("f1", "srv-a"), validation_plan=True, remediation_kind="restore_control")
    async with risk.world.sessions() as session:
        case = await open_cases.locked_case(session, risk.case_id)
        await validation_record.record_validation(
            session, case, provider="openaev", kind="simulation", ref="run-1", result="passed", now=_at(1)
        )
        await session.commit()
    assert await risk.state() == OPEN


async def test_a_misplaced_finding_keeps_the_case(risk: _Risk) -> None:
    """#6828: a check of the fix of this case says nothing of a finding the scoped join put there with another one."""
    await risk.accept(
        ("f1", "srv-a"), ("f2", "srv-a", OTHER), stored=False, validation_plan=True, remediation_kind="restore_control",
        keys=[f"patch:vulnerability/{CVE.lower()}"],
    )  # fmt: skip
    async with risk.world.sessions() as session:
        query = select(CtemSignal).where(CtemSignal.source_external_id == "f2")
        signal = (await session.execute(query)).scalar_one()
        params = {"case_id": str(risk.case_id)}
        joined = {"reason_code": JOINED_SCOPED_CASE_CODE, "reason_params": params}
        signal.decision = {**(signal.decision or {}), "joined_case": joined}
        await session.flush()
        case = await open_cases.locked_case(session, risk.case_id)
        why = await acceptance_restore.left_open(session, case, now=_at(1), checked=True)
        assert why == "a finding of another fix is open on the case"
        await validation_record.record_validation(
            session, case, provider="openaev", kind="simulation", ref="run-1", result="passed", now=_at(1)
        )
        await session.commit()
    assert await risk.sweep(2) == 0 and await risk.state() == OPEN


# ── no source finding: the inventory ────────────────────────────────────


@pytest.mark.parametrize(
    ("software", "read_at", "closes"),
    [
        # #6862: no source is known to have listed it; a listed one that goes is test_ctem_accepted_presence_6862.
        pytest.param(("gnu", "bash", "5.2"), inventory.READ_SINCE, False, id="not seen, read since"),
        pytest.param(("gnu", "bash", "5.2"), inventory.READ_BEFORE, False, id="not seen, read before"),
        pytest.param(("linux", "kernel", "6.6.130"), inventory.READ_SINCE, True, id="on the fix"),
        pytest.param(("linux", "kernel", "6.6.100"), inventory.READ_SINCE, False, id="below the fix"),
        pytest.param(None, inventory.READ_SINCE, False, id="no software read"),
        pytest.param(("gnu", "bash", "5.2"), inventory.NOW - timedelta(days=60), False, id="stale"),
    ],
)
async def test_a_case_with_no_source_finding(software: Any, read_at: datetime, closes: bool) -> None:
    async with inventory._database() as sessions, sessions() as session:
        org_id = await inventory._org(session)
        await inventory._asset(session, org_id, "srv-1", *([software] if software else []), at=read_at)
        owner = User(email="owner@example.com", full_name="Owner")
        session.add(owner)
        await session.flush()
        case = await inventory._case(
            session, org_id, "srv-1", state="accepted_risk", accepted_until=inventory.NOW + timedelta(days=30),
            accepted_reason="later", owner_user_id=owner.id, hops=[inventory._hop("srv-1")],
        )  # fmt: skip
        await fill_cases(session, now=inventory.NOW)
        assert await inventory._settle(session, case) is closes
        entry = (await session.execute(select(CtemAcceptedRisk))).scalar_one()
        assert (case.state == "resolved", entry.ended_at is not None) == (closes, closes)
        assert await inventory._notes(session, case) == [] or closes
