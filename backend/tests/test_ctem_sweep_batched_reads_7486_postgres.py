# SPDX-License-Identifier: Apache-2.0

"""#7486 on PostgreSQL: the case sweep reads its cases in batches, and decides each one as it did on its own."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, func, literal, select, update

from app.core.db_stats import db_stats_scope
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_title_count as titles
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.core import batched_reads, deadline
from app.services.ctem.core.sweep_round import PassRun
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import pending_events
from tests import test_ctem_unaffected_close_hold_6661_postgres as inventory
from tests.test_ctem_pass_deadlines_4063 import _Clock, _Redis
from tests.test_ctem_pass_deadlines_4063 import redis as redis

pytestmark = pytest.mark.integration

NOW = inventory.NOW
FIXES = {"linux kernel": inventory.KERNEL_FIXES}
KERNEL = ("linux", "kernel", "6.6.100")
BELOW, FIXED = "1.0", "2.0"
HOSTS = 12


async def _open_cases(session: Any, count: int) -> uuid.UUID:
    """*count* open patch cases with nothing to change, each on two devices below the fix."""
    org: uuid.UUID = await inventory._org(session)
    owner = User(email="owner@example.com", full_name="Owner")
    session.add(owner)
    await session.flush()
    for n in range(HOSTS):
        await inventory._asset(session, org, f"srv-{n:02}", KERNEL, at=NOW, os_family="Linux")
    for n in range(count):
        hosts = [f"srv-{(n + k) % HOSTS:02}" for k in range(2)]
        cve = f"CVE-2026-{10000 + n}"
        case = await inventory._case(
            session, org, *hosts, hops=[inventory._hop(h) for h in hosts], fixed_versions=FIXES,
            title="Patch kernel on 2 devices", keys=[f"patch:vulnerability/{cve.lower()}"], owner_user_id=owner.id,
            state="analyzing", state_since=NOW,
        )  # fmt: skip
        signal = update(CtemSignal).where(CtemSignal.case_id == case.id)
        await session.execute(signal.values(subject_ref=cve, evidence={"cve": cve}))
    await session.commit()
    return org


async def _one(
    session: Any, org: uuid.UUID, host: str, version: str | None, *, at: datetime = inventory.READ_SINCE, **over: Any
) -> CtemCase:
    """An open patch case on *host*, for a product of its own that runs there in *version* and is fixed in 2.0."""
    app = f"app {host}"
    await inventory._asset(session, org, host, *([("acme", app, version)] if version else []), at=at)
    values = {"hops": [inventory._hop(host, app)], "product_label": app, "fixed_versions": {f"acme {app}": "2.0"}}
    case = await inventory._case(session, org, host, **{**values, **over})
    seen = update(CtemSignal).where(CtemSignal.case_id == case.id)
    await session.execute(seen.values(observed_at=inventory.DECIDED))
    return case


async def _one_by_one(*_: Any, **__: Any) -> dict[uuid.UUID, bool]:
    return {}


# ── the statements ──────────────────────────────────────────────────────


@pytest.fixture
def whole_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow machine sends a batch in parts, which is a few statements more: counted here without its speed."""
    monkeypatch.setattr(batched_reads, "QUIET_SECONDS", 1.0)


async def _statements(count: int) -> tuple[int, int]:
    """What the two passes send for *count* cases with nothing to change."""
    async with inventory._database() as sessions, sessions() as session:
        await _open_cases(session, count)
        with db_stats_scope() as retired:
            assert await close.close_unaffected_patch_cases(session, now=NOW) == 0
        with db_stats_scope() as counted:
            assert await titles.recount_open_titles(session, vertical="cyber", now=NOW) == 0
        assert await session.scalar(select(func.count()).select_from(CtemCaseEvent)) == 0
        return retired.statements, counted.statements


@pytest.mark.usefixtures("whole_batches")
async def test_the_statements_grow_with_the_batches_and_not_with_the_cases(redis: _Redis) -> None:
    few, many = await _statements(10), await _statements(100)
    batches = -(-100 // batched_reads.CASES)
    assert few[0] <= 40 and few[1] <= 15
    assert many[0] <= few[0] * batches and many[1] <= few[1] * batches


async def test_a_sweep_far_from_the_database_completes_in_one_run_and_says_what_each_step_sent(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """15 ms a statement on a clock the statements alone move: 1,000 of them are 15 of the 20 seconds."""

    async def nothing(*_: Any, **__: Any) -> int:
        return 0

    async with inventory._database() as sessions, sessions() as session:
        await _open_cases(session, 200)
        with monkeypatch.context() as patch:  # The other steps first write what they owe these cases.
            patch.setattr(close, "close_unaffected_patch_cases", nothing)
            patch.setattr(titles, "recount_open_titles", nothing)
            for _ in range(4):
                await case_sweep.sweep(session, events=pending_events.PendingEvents(), now=NOW)
                await session.commit()
        redis.kv.clear()  # The product fix pass is due, as at every hourly round.
        clock = _Clock()
        for module in (case_sweep, deadline):
            monkeypatch.setattr(module, "time", clock)

        def travelled(*_: Any) -> None:
            clock.advance(0.015)

        engine = session.bind.sync_engine
        event.listen(engine, "before_cursor_execute", travelled)
        progress: dict[str, Any] = {}
        counts = await case_sweep.sweep(
            session, events=pending_events.PendingEvents(), now=NOW, deadline=clock.now + 20, progress=progress
        )
        event.remove(engine, "before_cursor_execute", travelled)
        assert "stopped_at_step" not in counts and counts["steps_done"] == len(case_sweep.SWEEP_STEPS)
        assert set(counts["db"]) == {"control fold", *case_sweep.SWEEP_STEPS}
        assert all(step["statements"] > 0 and step["ms"] >= 0 for step in counts["db"].values())
        assert sum(step["statements"] for step in counts["db"].values()) < 500
        assert progress["db"] == counts["db"]


# ── the decisions ───────────────────────────────────────────────────────


async def _every_kind(session: Any) -> dict[str, uuid.UUID]:
    """One case of each kind the pass meets, by name."""
    org = await inventory._org(session)
    owner = User(email="owner@example.com", full_name="Owner")
    session.add(owner)
    await session.flush()
    ids: dict[str, uuid.UUID] = {}

    async def case(name: str, version: str | None = None, **over: Any) -> CtemCase:
        made = await _one(session, org, name, version, **over)
        ids[name] = made.id
        return made

    def card(made: Any) -> None:
        key = f"ctem:ctem.validation.non_readonly:{made.id}"
        session.add(WorkItem(title="Decide", status="open", needs_human=True, correlation_key=key))

    await case("on-the-fix", FIXED)
    await case("below-the-fix", BELOW)
    await case("unreadable", FIXED)
    # Last seen by its signal four days ago: stale at the second round, with no write at all.
    await case("quiet", at=inventory.READ_BEFORE, hops=[])
    card(await case("quiet-with-a-card", at=inventory.READ_BEFORE, hops=[]))
    held = await case("proven-affected", FIXED, at=inventory.READ_BEFORE)
    inventory._scope(session, held, "proven affected")
    # An accepted risk is held to a stricter proof (#6841).
    accepted = {
        "state": "accepted_risk",
        "accepted_until": NOW + timedelta(days=90),
        "accepted_reason": "r",
        "owner_user_id": owner.id,
    }
    await case("accepted-below-the-fix", BELOW, **accepted)
    await case("accepted-on-the-fix", FIXED, **accepted)
    await session.commit()
    return ids


async def _decided(monkeypatch: pytest.MonkeyPatch, *, together: bool) -> list[dict[str, Any]]:
    """The state of each case and what its record says, after a round and after another one two months later."""
    decide = close.decide_case
    out = []
    async with inventory._database() as sessions, sessions() as session:
        ids = await _every_kind(session)

        async def unreadable(db: Any, case: CtemCase, *args: Any, **values: Any) -> Any:
            if case.id == ids["unreadable"]:
                raise RuntimeError("this case cannot be read")
            return await decide(db, case, *args, **values)

        with monkeypatch.context() as patch:
            patch.setattr(close, "decide_case", unreadable)
            if not together:
                patch.setattr(close, "_nothing_to_write", _one_by_one)
            for days in (0, 60):
                now = NOW + timedelta(days=days)
                closed = await close.close_unaffected_patch_cases(session, now=now)
                await session.commit()
                state: dict[str, Any] = {"closed": closed}
                for name, case_id in ids.items():
                    case = await session.get(CtemCase, case_id, populate_existing=True)
                    record = select(CtemCaseEvent.kind, CtemCaseEvent.reason).where(CtemCaseEvent.case_id == case_id)
                    rows = sorted((kind, reason or "") for kind, reason in (await session.execute(record)).all())
                    members = select(func.count()).where(CtemCaseIssue.case_id == case_id, CtemCaseIssue.open.is_(True))
                    state[name] = (case.state, case.resolution_kind, await session.scalar(members), rows)
                out.append(state)
    return out


async def test_the_cases_are_decided_as_one_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    together = await _decided(monkeypatch, together=True)
    assert together == await _decided(monkeypatch, together=False)
    first, later = together
    states = [{name: value[0] for name, value in r.items() if name != "closed"} for r in together]
    assert states[0]["on-the-fix"] == "resolved" and states[0]["quiet"] == "waiting_decision"
    assert states[1]["quiet"] == "resolved", "a device goes stale with no write at all"
    for name in ("below-the-fix", "unreadable", "proven-affected", "quiet-with-a-card"):
        assert states[1][name] == "waiting_decision", name
    assert states[1]["accepted-below-the-fix"] == "accepted_risk"
    assert ("note", f"{close.HELD}: {close.HELD_AFFECTED}") in first["proven-affected"][3]
    # The close of a case whose decision waits for a person is proposed, on its record alone.
    assert len(later["quiet-with-a-card"][3]) > len(first["quiet-with-a-card"][3])


async def _after_the_batch(
    monkeypatch: pytest.MonkeyPatch, change: Callable[[Any, CtemCase], Any]
) -> tuple[int, str, int]:
    """Two cases to close, one of them changed by another writer once the batch read them."""
    read = close._nothing_to_write
    async with inventory._database() as sessions, sessions() as session:
        org = await inventory._org(session)
        cases = []
        for name in ("srv-1", "srv-2"):
            cases.append(await _one(session, org, name, FIXED))
        await session.commit()
        case_id = cases[0].id

        async def then_changed(*args: Any, **values: Any) -> dict[uuid.UUID, bool]:
            answer = await read(*args, **values)
            assert answer == {c.id: False for c in cases}
            async with sessions() as other:
                row = await other.get(CtemCase, case_id)
                await change(other, row)
                await other.commit()
            return answer

        monkeypatch.setattr(close, "_nothing_to_write", then_changed)
        closed = await close.close_unaffected_patch_cases(session, now=NOW)
        await session.commit()
        async with sessions() as after:
            case = await after.get(CtemCase, case_id)
            record = select(func.count()).where(CtemCaseEvent.case_id == case_id)
            return closed, case.state, await after.scalar(record)


async def test_a_member_added_after_the_batch_read_keeps_the_case_open(monkeypatch: pytest.MonkeyPatch) -> None:
    async def another_device(other: Any, case: CtemCase) -> None:
        await inventory._asset(other, case.organization_id, "srv-3", ("acme", "app srv-1", BELOW))
        held = select(CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case.id)
        signal = await other.get(CtemSignal, uuid.UUID(await other.scalar(held)))
        signal.decision = {**signal.decision, "reconcile": {"assets": ["srv-1", "srv-3"], "primary_assets": []}}

    assert await _after_the_batch(monkeypatch, another_device) == (1, "waiting_decision", 0)


async def test_a_case_closed_after_the_batch_read_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    async def closed(_other: Any, case: CtemCase) -> None:
        case.state, case.resolution_kind = "resolved", "fixed"

    assert await _after_the_batch(monkeypatch, closed) == (1, "resolved", 0)


async def test_a_case_another_writer_holds_is_decided_on_what_that_writer_leaves(redis: _Redis) -> None:
    async with inventory._database() as sessions, sessions() as session, sessions() as other:
        org = await inventory._org(session)
        cases = []
        for name in ("srv-1", "srv-2"):
            cases.append(await _one(session, org, name, FIXED))
        await session.commit()
        held = select(CtemCase).where(CtemCase.id == cases[0].id).with_for_update()
        row = (await other.execute(held)).scalar_one()
        running = asyncio.create_task(close.close_unaffected_patch_cases(session, now=NOW))
        await asyncio.sleep(1)
        assert not running.done(), "the pass waits for the writer"
        row.state, row.resolution_kind = "resolved", "fixed"
        await other.commit()
        assert await running == 1
        await session.commit()
        written = select(func.count()).where(CtemCaseEvent.case_id == cases[0].id)
        assert await other.scalar(written) == 0


async def test_a_pass_cut_at_its_deadline_goes_on_after_the_last_case_decided(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads of a batch take the whole deadline: what they settled is kept, and the next pass goes on after it."""
    monkeypatch.setattr(batched_reads, "CASES", 3)
    clock = _Clock()
    monkeypatch.setattr(deadline, "time", clock)
    read = close._nothing_to_write

    async def slow(*args: Any, **values: Any) -> dict[uuid.UUID, bool]:
        answer = await read(*args, **values)
        clock.advance(100)
        return answer

    monkeypatch.setattr(close, "_nothing_to_write", slow)
    async with inventory._database() as sessions, sessions() as session:
        org = await inventory._org(session)
        for n in range(7):
            # Every other case is to be closed.
            await _one(session, org, f"srv-{n}", BELOW if n % 2 else FIXED, id=uuid.UUID(int=n + 1))
        await session.commit()
        run, closed, cuts = PassRun(), 0, 0
        for _ in range(7):
            run.cut = False
            closed += await close.close_unaffected_patch_cases(session, now=NOW, deadline=clock.now + 1, run=run)
            await session.commit()
            if not run.cut:
                break
            cuts += 1
        assert not run.cut and closed == 4 and cuts > 1


# ── the reads ───────────────────────────────────────────────────────────


async def test_the_reads_of_a_batch_answer_as_the_session_does_in_one_statement() -> None:
    async with inventory._database() as sessions, sessions() as session:
        org = await _open_cases(session, 6)
        ids = list((await session.execute(select(CtemCase.id))).scalars())
        named = select(CtemCase.id).where(CtemCase.organization_id == org).cte("named")
        queries: dict[str, Callable[[uuid.UUID], Any]] = {
            "rows": lambda i: select(CtemCase).where(CtemCase.id == i),
            "columns": lambda i: select(CtemCase.id, CtemCase.title.label("t")).where(CtemCase.id == i),
            "ordered": lambda i: select(CtemCase.id).where(CtemCase.id != i).order_by(CtemCase.id.desc()).limit(3),
            "nothing": lambda i: select(CtemCase.id).where(CtemCase.id == i, CtemCase.title == "none"),
            "named with": lambda i: select(named.c.id).where(named.c.id == i),
        }
        for label, query in queries.items():
            answers: dict[uuid.UUID, list[Any]] = {}

            def asking(case_id: uuid.UUID, query: Any = query, answers: Any = answers) -> batched_reads.Work:
                async def ask(reads: Any) -> None:
                    answers[case_id] = [tuple(r) for r in (await reads.execute(query(case_id))).all()]

                return ask

            with db_stats_scope() as stats:
                assert await batched_reads.idle(session, [asking(i) for i in ids]) == [True] * len(ids), label
            # A savepoint and its release besides; the name of a WITH is taken once, so that one is not joined.
            assert stats.statements == 2 + (len(ids) if label == "named with" else 1), label
            for case_id in ids:
                alone = [tuple(r) for r in (await session.execute(query(case_id))).all()]
                if label == "rows":
                    assert [r[0].id for r in answers[case_id]] == [r[0].id for r in alone]
                    assert answers[case_id][0][0] is not alone[0][0], "the session never meets a row of the batch"
                else:
                    assert answers[case_id] == alone, label


async def test_a_decision_that_would_write_is_left_to_its_caller() -> None:
    async with inventory._database() as sessions, sessions() as session:
        await _open_cases(session, 1)
        case = (await session.execute(select(CtemCase))).scalar_one()

        async def reads_only(reads: Any) -> None:
            await reads.execute(select(CtemCase.id))

        async def changes(reads: Any) -> None:
            (await reads.execute(select(CtemCase))).scalar_one().title = "another"

        async def changes_the_copy(reads: Any) -> None:
            reads.copy(case).title = "another"

        async def adds(reads: Any) -> None:
            reads.add(CtemCaseEvent(case_id=case.id))

        async def adds_and_hides_it(reads: Any) -> None:
            try:
                reads.add(CtemCaseEvent(case_id=case.id))
            except Exception:
                return

        async def locks(reads: Any) -> None:
            await reads.execute(select(CtemCase).with_for_update())

        async def updates(reads: Any) -> None:
            await reads.execute(update(CtemCase).values(title="another"))

        works = [reads_only, changes, changes_the_copy, adds, adds_and_hides_it, locks, updates, reads_only]
        assert await batched_reads.idle(session, works) == [True, *[False] * 6, True]
        await session.commit()
        await session.refresh(case)
        assert case.title == "Patch kernel on 2 devices"
        assert await session.scalar(select(func.count()).select_from(CtemCaseEvent)) == 0


async def test_a_read_that_fails_leaves_the_others_of_its_batch_decided() -> None:
    async with inventory._database() as sessions, sessions() as session:
        await _open_cases(session, 1)

        async def reads_only(reads: Any) -> None:
            await reads.execute(select(CtemCase.id))

        async def fails(reads: Any) -> None:
            await reads.execute(select(literal(1) / literal(0)))

        # Halved down to the one that fails: its last neighbour is alone then, and one case is no batch.
        answers = await batched_reads.idle(session, [reads_only, reads_only, fails, reads_only])
        assert answers == [True, True, False, False]
        assert await session.scalar(select(func.count()).select_from(CtemCase)) == 1, "the session still reads"


async def test_a_batch_holds_a_bounded_number_of_members(monkeypatch: pytest.MonkeyPatch) -> None:
    async with inventory._database() as sessions, sessions() as session:
        await _open_cases(session, 6)
        ids = list((await session.execute(select(CtemCase.id).order_by(CtemCase.id))).scalars())
        assert await batched_reads.next_batch(session, ids) == ids
        monkeypatch.setattr(batched_reads, "MEMBERS", 4)
        assert await batched_reads.next_batch(session, ids) == ids[:4]
        monkeypatch.setattr(batched_reads, "MEMBERS", 0)
        assert await batched_reads.next_batch(session, ids) == ids[:1], "a case larger than a batch goes alone"
        monkeypatch.setattr(batched_reads, "CASES", 2)
        monkeypatch.setattr(batched_reads, "MEMBERS", 100)
        assert await batched_reads.next_batch(session, ids) == ids[:2]
