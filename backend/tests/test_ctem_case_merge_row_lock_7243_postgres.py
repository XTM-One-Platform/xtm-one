"""Overlapping writes of one case's keys, tickets and pinned issues keep every one of them (#7243).

``merge_cases`` read the survivor without a lock and wrote its three lists back whole: a second merge that
read it before the first committed overwrote them with its older copy, so a key and a ticket were on no case
any more. A signal joining the case, a split and a lone re-key rewrote ``keys`` the same way. Each of them now
locks the rows and reads them again first. Two real transactions overlap in every test: neither SQLite nor a
fake shows the wait.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.organization import Organization
from app.services.ctem.cases import case_fold, case_locks, case_merge, case_open, duplicate_merge
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.scoping import admission, case_fix, case_join, fix_resolution, open_cases

pytestmark = pytest.mark.integration

Sessions = async_sessionmaker[AsyncSession]
BASE, KEY_A, KEY_B, KEY_NEW = (f"patch:vulnerability/cve-2026-{n}" for n in (1000, 1001, 1002, 1003))
SINCE = datetime.now(UTC) - timedelta(days=3)


@asynccontextmanager
async def _database() -> AsyncIterator[Sessions]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemmergelock", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _seed(sessions: Sessions, *names: str) -> SimpleNamespace:
    """The survivor ``base`` and one case per name, each with its own key, ticket, pinned issue and member."""
    keys = {"base": BASE, "a": KEY_A, "b": KEY_B}
    out = SimpleNamespace(org=uuid.uuid4())
    async with sessions() as session:
        session.add(Organization(id=out.org, name="Org", role="primary"))
        await session.flush()
        for index, name in enumerate(["base", *names]):
            case = CtemCase(
                id=uuid.uuid4(),
                organization_id=out.org,
                vertical="cyber",
                title=f"Patch {name}",
                remediation_kind="patch",
                keys=[keys[name]],
                pinned_issues=[f"opencti:vuln--{name}"],
                tickets=[{"integration": "jira", "key": f"T-{name}"}],
                state="new",
                state_since=SINCE,
                created_at=SINCE + timedelta(hours=index),
            )
            session.add(case)
            await session.flush()
            session.add(CtemCaseIssue(case_id=case.id, source="opencti", external_id=f"vuln--{name}", open=True))
            setattr(out, name, case.id)
        await session.commit()
    return out


async def _merge(session: AsyncSession, world: SimpleNamespace, target: uuid.UUID, *sources: uuid.UUID) -> CtemCase:
    return await case_merge.merge_cases(
        session,
        organization_id=world.org,
        vertical="cyber",
        target_id=target,
        source_ids=sources,
        actor=str(uuid.uuid4()),
        reason="same fix",
    )


async def _until_waiting(sessions: Sessions, task: asyncio.Task[Any]) -> None:
    """Return once a transaction of this database waits for a lock (or *task* ended without waiting)."""
    async with sessions() as watcher:
        for _ in range(200):
            blocked = await watcher.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
            await watcher.rollback()
            if blocked or task.done():
                return
            await asyncio.sleep(0.02)
    raise AssertionError("no transaction waited for the first one's lock")


async def _overlap(sessions: Sessions, holder: AsyncSession, second: Coroutine[Any, Any, Any]) -> Any:
    """Start *second* while *holder*'s transaction is open, commit *holder* once it waits; its outcome."""
    task = asyncio.create_task(second)
    await _until_waiting(sessions, task)
    assert not task.done(), "the second write did not overlap the first"
    await holder.commit()
    return (await asyncio.gather(task, return_exceptions=True))[0]


async def _merged_alone(
    sessions: Sessions, world: SimpleNamespace, target: uuid.UUID, *sources: uuid.UUID
) -> uuid.UUID:
    async with sessions() as session:
        await _merge(session, world, target, *sources)
        await session.commit()
        return target


async def _state(sessions: Sessions, case_id: uuid.UUID) -> SimpleNamespace | None:
    async with sessions() as session:
        case = await session.get(CtemCase, case_id)
        if case is None:
            return None
        members = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id))).scalars()
        merges = await session.execute(
            select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "merge")
        )
        return SimpleNamespace(
            keys=sorted(case.keys or []),
            tickets=sorted(t["key"] for t in case.tickets or []),
            pinned=sorted(case.pinned_issues or []),
            members=sorted(m.external_id for m in members),
            merges=len(list(merges.scalars())),
        )


ALL_THREE = SimpleNamespace(
    keys=[BASE, KEY_A, KEY_B],
    tickets=["T-a", "T-b", "T-base"],
    pinned=["opencti:vuln--a", "opencti:vuln--b", "opencti:vuln--base"],
    members=["vuln--a", "vuln--b", "vuln--base"],
    merges=2,
)


# --- Merges -----------------------------------------------------------------------------


@pytest.mark.parametrize("overlapping", [True, False], ids=["overlapping", "one-after-the-other"])
async def test_two_merges_into_one_survivor_keep_everything_of_both(overlapping: bool) -> None:
    async with _database() as sessions:
        world = await _seed(sessions, "a", "b")
        async with sessions() as first:
            await _merge(first, world, world.base, world.a)
            second = _merged_alone(sessions, world, world.base, world.b)
            if overlapping:
                assert await _overlap(sessions, first, second) == world.base
            else:
                await first.commit()
                await second
        assert await _state(sessions, world.base) == ALL_THREE
        assert await _state(sessions, world.a) is None and await _state(sessions, world.b) is None


async def test_one_case_merged_into_two_survivors_at_once_goes_to_the_first_only() -> None:
    async with _database() as sessions:
        world = await _seed(sessions, "a", "b")
        async with sessions() as first:
            await _merge(first, world, world.base, world.a)
            refused = await _overlap(sessions, first, _merged_alone(sessions, world, world.b, world.a))
        assert isinstance(refused, rules.CaseRuleError) and str(world.a) in str(refused)
        base, other = await _state(sessions, world.base), await _state(sessions, world.b)
        assert base is not None and other is not None
        assert base.keys == [BASE, KEY_A] and base.tickets == ["T-a", "T-base"]
        assert base.members == ["vuln--a", "vuln--base"] and base.merges == 1
        assert other.keys == [KEY_B] and other.tickets == ["T-b"] and other.members == ["vuln--b"]


async def test_two_merges_of_the_same_two_cases_in_opposite_directions_do_not_deadlock() -> None:
    async with _database() as sessions:
        world = await _seed(sessions, "a")
        outcomes = await asyncio.gather(
            _merged_alone(sessions, world, world.base, world.a),
            _merged_alone(sessions, world, world.a, world.base),
            return_exceptions=True,
        )
        kept = [o for o in outcomes if isinstance(o, uuid.UUID)]
        assert len(kept) == 1 and sum(isinstance(o, rules.CaseRuleError) for o in outcomes) == 1, outcomes
        state = await _state(sessions, kept[0])
        assert state is not None and state.keys == [BASE, KEY_A] and state.tickets == ["T-a", "T-base"]


@pytest.mark.parametrize("held", ["base", "a"], ids=["survivor-held", "merged-case-held"])
async def test_a_merge_that_cannot_lock_in_time_is_busy_and_changes_nothing(
    held: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service raises the lock wait; the tool and the API answer it as every other case write does."""
    from app.api.v1 import ctem_cases as api

    monkeypatch.setattr(case_locks, "CASE_LOCK_TIMEOUT", "200ms")
    async with _database() as sessions:
        world = await _seed(sessions, "a")

        async def primary(_db: object) -> object:
            return SimpleNamespace(id=world.org)

        async def seen(_db: object, _case_id: object, *_a: object) -> object:
            return (SimpleNamespace(demo=False), [], []), {}

        async def allowed(*_a: object) -> None:
            return None

        monkeypatch.setattr("app.services.organizations.get_primary", primary)
        monkeypatch.setattr(api, "visible_case", seen)
        monkeypatch.setattr(api, "require_acts_on", allowed)
        monkeypatch.setattr(api, "demo_hidden_from", lambda *_a: False)
        monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
        async with sessions() as holder:
            await holder.execute(select(CtemCase).where(CtemCase.id == getattr(world, held)).with_for_update())
            with pytest.raises(Exception) as raised:
                async with asyncio.timeout(20):
                    await _merged_alone(sessions, world, world.base, world.a)
            assert case_locks.is_lock_wait(raised.value), raised.value
            async with sessions() as session:
                with pytest.raises(HTTPException) as answered:
                    await api.merge_ctem_cases(
                        api.CaseMerge(target_id=world.base, case_ids=[world.a]),
                        db=session,
                        user=SimpleNamespace(id=uuid.uuid4(), ctem_vertical="cyber"),  # type: ignore[arg-type]
                    )
            await holder.rollback()
        assert answered.value.status_code == 409
        assert str(answered.value.detail).startswith(f"Busy: case {world.base} is being written")
        base, other = await _state(sessions, world.base), await _state(sessions, world.a)
        assert base is not None and other is not None
        assert base.keys == [BASE] and base.tickets == ["T-base"] and base.merges == 0
        assert other.keys == [KEY_A] and other.tickets == ["T-a"]


def test_a_deadlock_postgresql_breaks_is_answered_busy() -> None:
    """Its victim was rolled back whole: nothing was changed and the same call can be made again."""

    class DeadlockDetectedError(Exception):
        sqlstate = "40P01"

    wrapper = RuntimeError("statement failed")
    wrapper.__cause__ = DeadlockDetectedError("deadlock detected")
    assert case_locks.is_lock_wait(wrapper)


# --- The sweep's folds ------------------------------------------------------------------


async def _fold(session: AsyncSession, world: SimpleNamespace, target: uuid.UUID, source: uuid.UUID) -> bool:
    survivor, other = await session.get(CtemCase, target), await session.get(CtemCase, source)
    assert survivor is not None and other is not None
    return await case_fold.fold_cases(
        session, world.org, "cyber", survivor, [other], duplicate_merge.DUPLICATE_MERGE_REASON, datetime.now(UTC)
    )


@pytest.mark.parametrize("sweep_first", [True, False], ids=["sweep-first", "agent-first"])
async def test_a_sweep_fold_and_an_agent_merge_on_one_survivor_both_land(sweep_first: bool) -> None:
    async with _database() as sessions:
        world = await _seed(sessions, "a", "b")

        async def folded() -> bool:
            async with sessions() as sweep:
                done = await _fold(sweep, world, world.base, world.b)
                await sweep.commit()
                return done

        async with sessions() as first:
            if sweep_first:
                assert await _fold(first, world, world.base, world.b)
                second: Coroutine[Any, Any, Any] = _merged_alone(sessions, world, world.base, world.a)
            else:
                await _merge(first, world, world.base, world.a)
                second = folded()
            outcome = await _overlap(sessions, first, second)
        assert outcome == world.base if sweep_first else outcome is True, outcome
        assert await _state(sessions, world.base) == ALL_THREE


async def test_a_sweep_skips_a_busy_fold_and_takes_it_on_its_next_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(case_locks, "CASE_LOCK_TIMEOUT", "200ms")
    async with _database() as sessions:
        world = await _seed(sessions, "a", "b")
        async with sessions() as sweep:
            async with sessions() as holder:
                await holder.execute(select(CtemCase).where(CtemCase.id == world.a).with_for_update())
                async with asyncio.timeout(20):
                    assert await _fold(sweep, world, world.base, world.a) is False
                    assert await _fold(sweep, world, world.base, world.b) is True, "the pass goes on after a busy fold"
                await holder.rollback()
            await sweep.commit()
            assert await _fold(sweep, world, world.base, world.a) is True
            await sweep.commit()
        assert await _state(sessions, world.base) == ALL_THREE


async def test_a_sweep_re_keys_a_lone_case_from_the_keys_it_holds_now_or_leaves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(case_locks, "CASE_LOCK_TIMEOUT", "200ms")
    async with _database() as sessions:
        world = await _seed(sessions, "a")
        async with sessions() as sweep:
            case = await sweep.get(CtemCase, world.base)
            gone = await sweep.get(CtemCase, world.a)
            assert case is not None and gone is not None
            async with sessions() as holder:
                await holder.execute(select(CtemCase).where(CtemCase.id == world.base).with_for_update())
                async with asyncio.timeout(20):
                    assert await case_locks.held_for_rekey(sweep, case) is False
                assert await sweep.scalar(text("SELECT 1")) == 1, "the pass goes on"
                await holder.rollback()
            await _merged_alone(sessions, world, world.base, world.a)
            assert await case_locks.held_for_rekey(sweep, case) is True and case.keys == [BASE, KEY_A]
            assert await case_locks.held_for_rekey(sweep, gone) is False
            await sweep.rollback()


async def test_a_merge_leaves_the_lock_timeout_of_its_transaction_as_it_was() -> None:
    """A bound left in force would fail the later key-lock waits of the same sweep."""
    async with _database() as sessions:
        world = await _seed(sessions, "a", "b")
        async with sessions() as session:
            before = await session.scalar(text("SELECT current_setting('lock_timeout')"))
            await _merge(session, world, world.base, world.a)
            assert await session.scalar(text("SELECT current_setting('lock_timeout')")) == before
            await session.execute(text("SELECT set_config('lock_timeout', '7s', true)"))
            await _merge(session, world, world.base, world.b)
            assert await session.scalar(text("SELECT current_setting('lock_timeout')")) == "7s"
            await session.rollback()


async def test_a_merge_keeps_what_its_own_transaction_changed_on_the_cases() -> None:
    """The locked read replaces the loaded rows: a change not flushed yet is written first, never dropped."""
    async with _database() as sessions:
        world = await _seed(sessions, "a")
        async with sessions() as session:
            survivor = await session.get(CtemCase, world.base)
            assert survivor is not None
            survivor.keys = [*(survivor.keys or []), KEY_NEW]
            await _merge(session, world, world.base, world.a)
            await session.commit()
        state = await _state(sessions, world.base)
        assert state is not None and state.keys == [BASE, KEY_A, KEY_NEW]


# --- The other writes of a case's keys --------------------------------------------------


async def _join(sessions: Sessions, world: SimpleNamespace, alias: str) -> uuid.UUID | None:
    async with sessions() as session:
        case = await open_cases.open_case_for_key(session, world.org, "cyber", KEY_NEW, (alias,))
        await session.commit()
        return case.id if case is not None else None


@pytest.mark.parametrize("alias", [BASE, KEY_A], ids=["joins-the-survivor", "joins-the-merged-case"])
async def test_a_signal_joining_during_a_merge_adds_its_key_to_the_survivor(alias: str) -> None:
    """The case it matched may be merged away while it waits: it joins the survivor, which holds the key now."""
    async with _database() as sessions:
        world = await _seed(sessions, "a")
        async with sessions() as first:
            await _merge(first, world, world.base, world.a)
            assert await _overlap(sessions, first, _join(sessions, world, alias)) == world.base
        state = await _state(sessions, world.base)
        assert state is not None and state.keys == [BASE, KEY_A, KEY_NEW]


async def test_adding_a_key_keeps_what_the_join_already_changed_on_the_case() -> None:
    """A join sets the severity and the SLA before it adds the fix key: the locked read never drops them."""
    async with _database() as sessions:
        world = await _seed(sessions)
        async with sessions() as session:
            case = await session.get(CtemCase, world.base)
            assert case is not None
            case.severity, case.product_label = "P1", "left-pad"
            assert await open_cases.add_keys(session, case, KEY_NEW)
            await session.commit()
        async with sessions() as session:
            stored = await session.get(CtemCase, world.base)
            assert stored is not None and stored.keys == [BASE, KEY_NEW]
            assert (stored.severity, stored.product_label) == ("P1", "left-pad")


async def test_a_family_join_during_a_merge_adds_its_key_to_the_survivor() -> None:
    family = "upgrade:github/acme/api#left-pad@"
    fix = SimpleNamespace(family=family, key=f"{family}2.0.0", fixed_version=None, title="Upgrade left-pad")
    async with _database() as sessions:
        world = await _seed(sessions, "a")
        async with sessions() as session:
            case = await session.get(CtemCase, world.base)
            assert case is not None
            case.remediation_kind, case.keys = "upgrade", [f"{family}1.0.0"]
            await session.commit()

        async def join() -> None:
            async with sessions() as session:
                await case_open._open_case_for_family(session, world.org, "cyber", fix, now=datetime.now(UTC))  # type: ignore[arg-type]
                await session.commit()

        async with sessions() as first:
            await _merge(first, world, world.base, world.a)
            assert await _overlap(sessions, first, join()) is None
        state = await _state(sessions, world.base)
        assert state is not None and state.keys == sorted([KEY_A, f"{family}1.0.0", f"{family}2.0.0"])


async def test_a_pass_holding_its_open_cases_adds_a_key_to_what_the_case_holds_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass read its open cases before the merge committed: its copy is old when a held row joins."""
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=None,
        case_id=None,
        decision={"outcome": "watchlist", "reason_code": sorted(admission.ADMISSION_HOLD_CODES)[0]},
    )

    async def yes(*_a: object, **_kw: object) -> bool:
        return True

    async def no(*_a: object, **_kw: object) -> None:
        return None

    monkeypatch.setattr("app.services.ctem.scoping.opening_pause.is_on", yes)
    monkeypatch.setattr("app.services.ctem.scoping.accepted_sightings.hold_on_accepted", no)
    monkeypatch.setattr(case_join, "upgrade_join_refused", no)
    monkeypatch.setattr(case_join, "link_signal", yes)
    monkeypatch.setattr(fix_resolution, "fix_of", lambda _signal: SimpleNamespace(key=KEY_NEW))
    async with _database() as sessions:
        world = await _seed(sessions, "a")
        async with sessions() as session:
            case = await session.get(CtemCase, world.base)
            assert case is not None
            case.remediation_kind = "upgrade"
            await session.commit()
        async with sessions() as session:
            with open_cases.open_cases_per_pass():
                held = next(
                    c for c in await open_cases.read_open_cases(session, world.org, "cyber") if c.id == world.base
                )

                async def covering(*_a: object, **_kw: object) -> CtemCase:
                    return held

                monkeypatch.setattr(case_join, "covering_case", covering)
                await _merged_alone(sessions, world, world.base, world.a)
                assert await case_join.join_held_signal(session, signal) is held  # type: ignore[arg-type]
                await session.commit()
        state = await _state(sessions, world.base)
        assert state is not None and state.keys == [BASE, KEY_A, KEY_NEW]


@pytest.mark.parametrize("gone", ["merged", "closed"])
async def test_a_signal_whose_case_goes_before_its_fix_key_is_added_never_links_to_it(
    gone: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The matched case is merged away or closed after the lookup: the signal joins the survivor, or opens its own."""
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=None,
        case_id=None,
        state="confirmed",
        decision={"outcome": "case"},
        evidence={},
        trigger_path="new_vulnerability",
        subject_kind="asset",
        subject_ref="host-1",
        subject_label="host-1",
    )
    fix = case_fix.CaseFix(key=KEY_A, kind="patch", title="Patch a", extra_keys=(KEY_NEW,))
    looked_up: list[uuid.UUID] = []
    linked: list[uuid.UUID] = []

    async def yes(*_a: object, **_kw: object) -> bool:
        return True

    async def no(*_a: object, **_kw: object) -> None:
        return None

    async def link(_db: object, _signal: object, case: CtemCase, **_kw: object) -> bool:
        linked.append(case.id)
        return True

    for target in (
        "scoping.accepted_sightings.hold_on_accepted",
        "cases.case_drift_declared.drop_if_declared",
        "scoping.resolved_sighting.hold_on_resolved",
        "scoping.settled_relevance.hold_on_settled",
        "scoping.decided_hold.hold_on_decided",
        "cases.case_title_count.follow_devices",
    ):
        monkeypatch.setattr(f"app.services.ctem.{target}", no)
    monkeypatch.setattr("app.services.ctem.scoping.opening_pause.is_on", yes)
    monkeypatch.setattr("app.services.ctem.cases.opening_budget.take_opening_token", yes)
    monkeypatch.setattr(fix_resolution, "fix_of", lambda _signal: fix)
    monkeypatch.setattr(case_join, "link_signal", link)
    monkeypatch.setattr(case_open, "_resolved_on_inventory", no)
    async with _database() as sessions:
        world = await _seed(sessions, "a")
        signal.organization_id = world.org

        async def goes_meanwhile(_db: object, _signal: object, case: CtemCase) -> bool:
            looked_up.append(case.id)
            if len(looked_up) > 1:
                return False
            if gone == "merged":
                await _merged_alone(sessions, world, world.base, world.a)
            else:
                async with sessions() as other:
                    closed = await other.get(CtemCase, world.a)
                    assert closed is not None
                    closed.state = "resolved"
                    await other.commit()
            return False

        monkeypatch.setattr(case_join, "upgrade_join_refused", goes_meanwhile)
        async with sessions() as session:
            async with asyncio.timeout(20):
                joined = await case_open.open_from_signal(session, signal)  # type: ignore[arg-type]
            await session.commit()
            assert joined is not None
            joined_id = joined.id
        assert looked_up[0] == world.a and linked == [joined_id] and joined_id != world.a
        state = await _state(sessions, joined_id)
        assert state is not None
        if gone == "merged":
            assert joined_id == world.base and state.keys == [BASE, KEY_A, KEY_NEW]
        else:
            assert joined_id != world.base and state.keys == [KEY_A, KEY_NEW]
            closed_state = await _state(sessions, world.a)
            assert closed_state is not None and closed_state.keys == [KEY_A]


async def test_a_split_during_a_merge_into_its_source_leaves_the_merged_keys_there() -> None:
    async with _database() as sessions:
        world = await _seed(sessions, "a")

        async def split() -> uuid.UUID:
            async with sessions() as session:
                case = await store.create_manual_case(
                    session,
                    organization_id=world.org,
                    vertical="cyber",
                    title="Split",
                    member_ids=["opencti:vuln--base"],
                    visible={"opencti:vuln--base"},
                    actor=str(uuid.uuid4()),
                )
                await session.commit()
                return case.id

        async with sessions() as first:
            await _merge(first, world, world.base, world.a)
            new_id = await _overlap(sessions, first, split())
        assert isinstance(new_id, uuid.UUID), new_id
        source, new = await _state(sessions, world.base), await _state(sessions, new_id)
        assert source is not None and new is not None, "the source keeps the merged member, so it is not folded"
        assert source.keys == [BASE, KEY_A] and source.pinned == ["opencti:vuln--a"]
        assert source.members == ["vuln--a"] and new.members == ["vuln--base"]
