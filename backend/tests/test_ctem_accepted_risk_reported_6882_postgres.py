# SPDX-License-Identifier: Apache-2.0

"""#6882 on PostgreSQL: a finding its source closed is no longer reported on the accepted risk that covers it."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, select

from app.api.v1 import ctem_accepted_risks as api
from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
from app.models.exposure_finding import ExposureFinding
from app.services.ctem.cases import case_unaffected_close as unaffected
from app.services.ctem.reporting import cases_view as ctem_cases_view
from app.services.ctem.risks import accepted_risk_view as views
from tests import test_ctem_accepted_risk_fixed_6841_postgres as fixes
from tests import test_ctem_accepted_risk_page_6744_postgres as pages
from tests import test_ctem_accepted_risk_tools_6744_postgres as agents

pytestmark = pytest.mark.integration

world, desk, page, risk = fixes.world, agents.desk, pages.page, fixes.risk
ONE, TWO = ("f1", "srv-a"), ("f2", "lap-c")


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every view the reads below were given: each is one ``read_view`` built."""
    read, out = ctem_cases_view.read_view, []

    async def kept(*args: Any, **values: Any) -> Any:
        out.append(await read(*args, **values))
        return out[-1]

    monkeypatch.setattr(ctem_cases_view, "read_view", kept)
    return out


async def _said(page: Any, desk: Any, entry: uuid.UUID) -> tuple[int, int, str]:
    """What the risk, its lines, the list, its filter and the agents' tools say, which is one answer."""
    one = await page.call(api.get_accepted_risk, entry)
    said = (one["reported_open"], one["reported_total"], one["reported"])
    lines = [(line["reported_open"], line["reported_total"]) for line in one["items"]]
    assert (sum(n for n, _ in lines), sum(n for _, n in lines)) == said[:2]
    [row] = [r for r in (await page.list())["items"] if r["id"] == str(entry)]
    told = await desk.call("get_ctem_accepted_risk", accepted_risk_id=str(entry))
    for other in (row, told):
        assert (other["reported_open"], other["reported_total"], other["reported"]) == said
    listed = (await desk.call("list_ctem_accepted_risks"))["accepted_risks"]
    assert [r["reported"] for r in listed if r["id"] == str(entry)] == [said[2]]
    for wanted in ("yes", "no"):
        found = {r["id"] for r in (await page.list(reported=[wanted]))["items"]}
        assert (str(entry) in found) is (wanted == said[2]), wanted
    return said


@pytest.mark.parametrize(
    ("found", "closed", "expected"),
    [
        ((ONE,), (), (1, 1, "yes")),
        ((ONE,), ("f1",), (0, 1, "no")),
        ((ONE, TWO), ("f1",), (1, 2, "yes")),
        ((ONE, TWO), ("f1", "f2"), (0, 2, "no")),
    ],
    ids=["open", "closed", "one of two", "both"],
)
async def test_what_the_source_closed_is_no_longer_reported(
    risk: Any, page: Any, desk: Any, built: list[Any], found: Any, closed: Any, expected: tuple[int, int, str]
) -> None:
    await risk.accept(*found)
    for days, ext in enumerate(closed, 1):
        await risk.close(ext, days)
    [entry] = await risk.entries()
    assert (entry.ended_at is not None) is (expected[2] == "no")
    assert await _said(page, desk, entry.id) == expected
    # The view says which signals the person may read, closed or not.
    assert built and all(len(view.open_ids) == len(found) for view in built)


async def test_a_finding_the_source_lists_again_is_reported_again(risk: Any, page: Any, desk: Any) -> None:
    await risk.accept(ONE)
    [entry] = await risk.entries()
    for closed, back in ((1, 2), (3, 4)):
        await risk.close("f1", closed)
        assert await _said(page, desk, entry.id) == (0, 1, "no")
        await risk.back("f1", back)
        assert await _said(page, desk, entry.id) == (1, 1, "yes")


@pytest.mark.parametrize(
    ("note", "said"),
    [
        ("alert fixed at GitHub on 2026-12-20: acme/portal alert 4", (0, 1, "no")),
        ("alert deleted at GitHub: acme/portal alert 4", (0, 1, "no")),
        ("asset archived: acme/portal (archived), alert 4", (1, 1, "yes")),
    ],
)
async def test_a_source_close_that_wrote_its_own_evidence(
    risk: Any, page: Any, desk: Any, note: str, said: tuple[int, int, str]
) -> None:
    await risk.accept(ONE)
    await risk.close("f1", note=note)
    [entry] = await risk.entries()
    assert await _said(page, desk, entry.id) == said


@pytest.mark.parametrize(
    "close",
    [
        {"evidence": unaffected.EVIDENCE, "reason": f"{unaffected.EVIDENCE}: srv-a"},
        {"evidence": "asset archived", "reason": "asset archived: srv-a"},
        {"reason": "replaced by a newer reading"},
    ],
    ids=["inventory", "retired", "replaced"],
)
async def test_a_signal_another_module_closed_is_still_reported(
    risk: Any, page: Any, desk: Any, world: Any, close: dict[str, str]
) -> None:
    await risk.accept(ONE)
    # Closed by its source once and listed again: the newest close is the one that counts.
    await risk.close("f1", 1)
    await risk.back("f1", 2)
    async with world.sessions() as session:
        member = (await session.execute(select(CtemCaseIssue))).scalar_one()
        member.open = False
        issue = f"signal:{member.external_id}"
        session.add(
            CtemCaseEvent(
                case_id=risk.case_id, actor="system", kind="issue_closed", at=fixes._at(3), issue=issue, **close
            )
        )
        assert (await session.execute(select(ExposureFinding.state))).scalar_one() == "open"
        await session.commit()
    [entry] = await risk.entries()
    assert await _said(page, desk, entry.id) == (1, 1, "yes")
    # Without a view, the same answer.
    async with world.sessions() as session:
        assert await views.reported_items(session, entry, None) == [(1, 1)]


def test_a_source_issue_reads_as_the_view_or_the_case_says() -> None:
    def member(open_: bool, source: str = "other") -> Any:
        return SimpleNamespace(source=source, external_id="1", open=open_, case_id=uuid.UUID(int=1))

    listed = SimpleNamespace(issues={"other:1": object()}, open_ids={"other:1"})
    gone = SimpleNamespace(issues=listed.issues, open_ids=set())
    unread = SimpleNamespace(issues={}, open_ids=set())
    for held in (True, False):
        assert views.is_open(member(held), listed, ()) is True
        assert views.is_open(member(held), gone, ()) is False
        assert views.is_open(member(held), unread, ()) is views.is_open(member(held), None, ()) is held
    # A signal reads the same with and without a view.
    by_source = {(uuid.UUID(int=1), "signal:1")}
    holds = SimpleNamespace(issues={"signal:1": object()}, open_ids={"signal:1"})
    for view in (holds, unread, None):
        assert views.is_open(member(True, "signal"), view, by_source) is True
        assert views.is_open(member(False, "signal"), view, ()) is True
        assert views.is_open(member(False, "signal"), view, by_source) is False


@pytest.mark.parametrize("note", [None, "alert fixed at GitHub: acme/portal alert 4"], ids=["usual", "own evidence"])
async def test_the_list_reads_the_closes_once_whatever_its_size(world: Any, note: str | None) -> None:
    statements: list[str] = []

    async def cost() -> tuple[int, int]:
        async with world.sessions() as session:
            engine = session.bind.sync_engine
            event.listen(engine, "before_cursor_execute", record)
            statements.clear()
            try:
                rows, _ = await views.read_rows(session, world.org, "cyber", now=fixes.NOW, sees=lambda _m: True)
            finally:
                event.remove(engine, "before_cursor_execute", record)
        assert {row["reported"] for row in rows} == {"no"}
        assert sum("ctem_case_events" in statement for statement in statements) == 1
        return len(rows), len(statements)

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    async def one(number: int) -> None:
        held = fixes._Risk(world)
        await held.accept((f"f{number}", f"srv-{number}"))
        await held.close(f"f{number}", note=note)

    await one(0)
    first = await cost()
    for number in range(1, 5):
        await one(number)
    assert (first[0], await cost()) == (1, (5, first[1]))
    assert await world.count(CtemAcceptedRisk) == 5
