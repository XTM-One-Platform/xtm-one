# SPDX-License-Identifier: Apache-2.0

"""#7486 on PostgreSQL: a case with nothing new to write costs the repairs and the closes of a round no statement."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

from app.core.db_stats import db_stats_scope
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset_record import OrganizationAssetChange, OrganizationAssetRecord
from app.models.work_item import WorkItem
from app.services.ctem.cases import acceptance_close, product_fix_repair
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.core import batched_reads, member_signal
from app.services.ctem.risks import close_reasons
from tests import test_ctem_accepted_risk_fixed_6841_postgres as accepted
from tests import test_ctem_case_asset_retire as assets
from tests import test_ctem_sweep_batched_reads_7486_postgres as sweep
from tests import test_ctem_unaffected_close_hold_6661_postgres as inventory
from tests.test_ctem_pass_deadlines_4063 import _Redis
from tests.test_ctem_pass_deadlines_4063 import redis as redis
from tests.test_ctem_sweep_batched_reads_7486_postgres import whole_batches as whole_batches

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("whole_batches")]

NOW = inventory.NOW
FEW, MANY = 4, 24
#: What a second page of a batch may add; far under one statement per case.
SLACK = 4
world = accepted.world

Pass = Callable[[Any], Awaitable[int]]


async def _events(session: Any) -> int:
    return int(await session.scalar(select(func.count()).select_from(CtemCaseEvent)))


async def _settled(session: Any, run: Pass) -> int:
    """The statements of *run* once it wrote what it owes."""
    for _ in range(2):
        await run(session)
        await session.commit()
    before = await _events(session)
    with db_stats_scope() as stats:
        assert await run(session) == 0
    await session.commit()
    assert await _events(session) == before
    return stats.statements


def _card(session: Any, case: CtemCase) -> WorkItem:
    """A decision of *case* that waits for a person."""
    options = [{"key": k, "label": f"Option {k}", "effect": "Nothing else changes."} for k in "AB"]
    item = WorkItem(
        title="Decide", status="open", needs_human=True, correlation_key=f"ctem:ctem.validation.non_readonly:{case.id}",
        ask={"question": "Test it?", "context": "A test.", "options": options, "recommendation": "A"},
    )  # fmt: skip
    session.add(item)
    return item


# ── the set-apart notes ─────────────────────────────────────────────────


async def _labels(redis: _Redis, count: int) -> int:
    async def due(session: Any) -> int:
        redis.kv.clear()
        return await product_fix_repair.repair_product_fixes(session, now=NOW)

    async with inventory._database() as sessions, sessions() as session:
        await sweep._open_cases(session, count)
        return await _settled(session, due)


async def test_the_product_fix_pass_sends_as_many_statements_for_10_cases_as_for_100(redis: _Redis) -> None:
    few, many = await _labels(redis, 10), await _labels(redis, 100)
    assert few <= 40 and many <= few * -(-100 // batched_reads.CASES)


async def _apart(monkeypatch: pytest.MonkeyPatch, *, together: bool) -> tuple[list[int], list[tuple[str, str]]]:
    """What two passes write on cases whose devices do not run the product, and on one whose device does."""

    async def one_by_one(_db: Any, works: Any, **_k: Any) -> list[bool]:
        return [False] * len(works)

    async with inventory._database() as sessions, sessions() as session:
        org = await inventory._org(session)
        for n in range(4):
            software = ("linux", "kernel", "6.6.100") if n == 3 else ("example", "viewer", "1.0")
            await inventory._asset(session, org, f"srv-{n}", software)
            await inventory._case(session, org, f"srv-{n}", title=f"case {n}", fixed_versions=sweep.FIXES)
        await session.commit()
        cases = list((await session.execute(select(CtemCase).order_by(CtemCase.title))).scalars())
        found = {s.case_id: s for s in (await session.execute(select(CtemSignal))).scalars()}
        wrote = []
        with monkeypatch.context() as patch:
            if not together:
                patch.setattr(batched_reads, "idle", one_by_one)
            for _ in range(2):
                pairs = [(c, [found[c.id]]) for c in cases]
                wrote.append(await product_fix_repair._record_all_set_apart(session, pairs, now=NOW))
                await session.flush()
        notes = select(CtemCase.title, CtemCaseEvent.to_value).join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
        return wrote, sorted((str(t), str(v)) for t, v in (await session.execute(notes)).all())


async def test_the_set_apart_notes_are_those_of_a_case_read_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    together = await _apart(monkeypatch, together=True)
    assert together == await _apart(monkeypatch, together=False)
    assert together == ([3, 0], [(f"case {n}", f"srv-{n}") for n in range(3)])


# ── the retired step ────────────────────────────────────────────────────


async def _close_as_archived(session: Any, case: CtemCase, signal: CtemSignal) -> None:
    """*case* as the retired close leaves it."""
    await session.execute(update(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id).values(open=False))
    said = {"case_id": case.id, "actor": "system", "at": NOW, "evidence": close_reasons.ARCHIVED}
    session.add(CtemCaseEvent(**said, kind="issue_closed", issue=f"signal:{signal.id}"))
    session.add(CtemCaseEvent(**said, kind="state", from_value="new", to_value="resolved"))
    case.state, case.resolution_kind = "resolved", retire.RESOLUTION


async def _retired(count: int) -> int:
    """*count* cases rightly closed on an archived repository, and as many whose close waits for a person."""

    async def run(session: Any) -> int:
        return await retire.close_retired_asset_cases(session, now=NOW)

    async with assets._database() as sessions, sessions() as session:
        org = await assets._org(session)
        for n in range(count):
            session.add(assets._record(org, f"acme/old-{n}", "inactive", f"old-{n}", tags=["archived"]))
            await _close_as_archived(session, *await assets._case_on(session, org, f"acme/old-{n}"))
            gone = {"name": f"gone-{n}", "source": "intune"}
            session.add(
                OrganizationAssetChange(
                    organization_id=org, entity="record", entity_id=uuid.uuid4(), op="delete", before=gone, after=None
                )
            )
            _card(session, (await assets._case_on(session, org, f"gone-{n}"))[0])
        await session.commit()
        statements = await _settled(session, run)
        offered = [i.ask["recommendation"] for i in (await session.execute(select(WorkItem))).scalars()]
        assert offered == [retire.PROPOSED_CLOSE_OPTION] * count, "the close is proposed on every card"
        notes = select(func.count()).where(CtemCaseEvent.reason.startswith(retire.PROPOSED_CLOSE))
        assert await session.scalar(notes) == count, "and once in the history"
        # The records that lose their tag say the closes were wrong: every one of these cases opens again.
        tagless = {"name": "old", "category": "source_code", "status": "inactive", "tags": []}
        await session.execute(update(OrganizationAssetRecord).values(fields=tagless))
        assert await retire.reopen_misretired_cases(session, now=NOW) == count
        return statements


async def test_a_retired_case_with_nothing_new_costs_no_statement() -> None:
    few, many = await _retired(FEW), await _retired(MANY)
    assert few <= 40 and many <= few + SLACK


async def _proposed(count: int) -> int:
    async def run(session: Any) -> int:
        return await close.close_unaffected_patch_cases(session, now=NOW + timedelta(days=60))

    async with inventory._database() as sessions, sessions() as session:
        org = await inventory._org(session)
        for n in range(count):
            _card(session, await sweep._one(session, org, f"quiet-{n}", None, at=inventory.READ_BEFORE, hops=[]))
        await session.commit()
        statements = await _settled(session, run)
        offered = [i.ask["recommendation"] for i in (await session.execute(select(WorkItem))).scalars()]
        assert offered == [retire.PROPOSED_CLOSE_OPTION] * count
        return statements


async def test_a_close_already_proposed_costs_no_statement() -> None:
    few, many = await _proposed(FEW), await _proposed(MANY)
    assert few <= 40 and many <= few + SLACK


async def test_an_accepted_case_not_proven_fixed_costs_no_statement(world: Any) -> None:
    async def run(session: Any) -> int:
        return await acceptance_close.close_fixed_acceptances(session, now=NOW)

    async def more(first: int, last: int) -> int:
        for n in range(first, last):
            await accepted._Risk(world).accept((f"f-{n}", f"srv-{n}", f"CVE-2026-{70000 + n}"))
        async with world.sessions() as session:
            # Closed with nothing that proves the fix.
            await session.execute(update(CtemCaseIssue).values(open=False))
            await session.commit()
            statements = await _settled(session, run)
            states = set((await session.execute(select(CtemCase.state))).scalars())
        assert states == {"accepted_risk"}
        return statements

    few = await more(0, FEW)
    many = await more(FEW, MANY)
    assert few <= 40 and many <= few + SLACK


# ── the signals of the members ──────────────────────────────────────────


async def test_the_signals_of_the_members_are_read_by_primary_key() -> None:
    async with inventory._database() as sessions, sessions() as session:
        await sweep._open_cases(session, 3)
        case_id = (await session.execute(select(CtemCase.id).limit(1))).scalar_one()
        held = await session.scalar(select(CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case_id))
        other = await session.scalar(select(CtemSignal.id).where(CtemSignal.case_id != case_id).limit(1))
        # Neither the member of another source nor a malformed id is a signal, and none stops the read.
        for source, external_id in (("jira", str(other)), ("signal", "not-an-id"), ("signal", "")):
            session.add(CtemCaseIssue(case_id=case_id, source=source, external_id=external_id, open=True))
        await session.commit()
        query = (
            select(CtemSignal.id)
            .join(CtemCaseIssue, CtemSignal.id == member_signal.member_signal_id())
            .where(CtemCaseIssue.case_id == case_id)
        )
        assert [str(i) for i in (await session.execute(query)).scalars()] == [held]
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        sql = query.compile(dialect=session.bind.dialect, compile_kwargs={"literal_binds": True})
        plan = "\n".join((await session.execute(text(f"EXPLAIN {str(sql).replace(':', chr(92) + ':')}"))).scalars())
        assert "ctem_signals_pkey" in plan and "Index Cond: (id = CASE" in plan, plan
