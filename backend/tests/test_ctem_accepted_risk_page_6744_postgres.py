# SPDX-License-Identifier: Apache-2.0

"""#6744 on PostgreSQL: what the accepted risks page reads and changes, and the one notice before they end."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.v1 import ctem_accepted_risks as api
from app.api.v1 import ctem_cases as cases_api
from app.models.activity import Activity
from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase
from app.models.user import User
from app.services import notification_feed as feed
from app.services import notify
from app.services.ctem.risks import accepted_risk_edit as edits
from app.services.ctem.risks import accepted_risk_notice as notice
from app.services.ctem.risks import accepted_risk_view as view
from app.services.ctem.risks import accepted_risks as ledger
from tests import test_ctem_accepted_risk_tools_6744_postgres as agents
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

A, B, NOW = base.CVE, base.OTHER, base.NOW
world, desk = base.world, agents.desk
_direct, _entries, _case_entry = agents._direct, agents._entries, agents._case_entry


class _Page:
    """The routes as the page calls them, for a person of each right."""

    def __init__(self, world: Any, people: dict[str, uuid.UUID]) -> None:
        self.world, self.people = world, people

    async def call(self, route: Any, *args: Any, who: str = "admin", **values: Any) -> Any:
        async with self.world.sessions() as db:
            return await route(*args, db=db, user=await db.get(User, self.people[who]), **values)

    async def list(self, who: str = "admin", **wanted: Any) -> Any:
        blank = dict.fromkeys(
            ("status", "accepted_by", "owner", "origin", "via", "reason_source", "subject", "covers", "priority",
             "reported", "changed_by", "ends", "accepted", "product", "primary_asset", "known_exploited", "held",
             "group", "case_id")
        )  # fmt: skip
        common = {"scope": "all", "search": "", "sort": "expires_at", "order": "asc", "offset": 0, "limit": 25}
        return await self.call(api.list_accepted_risks, who=who, **{**blank, **common, **wanted})

    async def held(self, risk: uuid.UUID, who: str = "admin", **wanted: Any) -> Any:
        common = {"search": "", "sort": "last_seen_at", "order": "desc", "offset": 0, "limit": 10}
        return await self.call(api.list_held_signals, risk, who=who, **{**common, **wanted})


@pytest.fixture
def page(world: Any, desk: Any, monkeypatch: pytest.MonkeyPatch) -> _Page:
    async def organization(_db: Any) -> uuid.UUID:
        held: uuid.UUID = world.org
        return held

    monkeypatch.setattr(cases_api, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(cases_api, "_organization_id", organization)
    monkeypatch.setattr(api, "datetime", agents._Clock)
    return _Page(world, desk.people)


async def test_the_page_scopes_filters_and_groups_on_the_server(world: Any, page: _Page) -> None:
    await _case_entry(world, "srv-a", "lap-b")
    await world.open(world.signal("srv-a"))
    await _direct(world, ledger.named_item("Example Server", []), until=None)
    await _direct(world, ledger.named_item(B, ["lap-c"]), until=NOW + timedelta(days=3))
    for wanted, count in (
        ({"scope": "active"}, 3), ({"scope": "ending_soon"}, 1), ({"scope": "ended"}, 0),
        ({"held": ["yes"]}, 1), ({"held": ["yes", "no"]}, 3), ({"known_exploited": ["yes"]}, 0),
        ({"ends": ["none"]}, 1), ({"accepted": ["unknown"]}, 3), ({"accepted": ["90"]}, 0),
        ({"product": ["Example Server"]}, 1), ({"primary_asset": ["unknown"]}, 2), ({"primary_asset": ["no"]}, 1),
        ({"scope": "ending_soon", "origin": ["case"]}, 0),
    ):  # fmt: skip
        answer = await page.list(**wanted)
        assert answer["total"] == count, wanted
    assert (await page.list(scope="ended"))["counts"] == {"active": 3, "ending_soon": 1, "ended": 0, "all": 3}
    whole = await page.list()
    assert whole["can_add"] and all(row["can_change"] for row in whole["items"])
    assert {c["value"]: c["count"] for c in whole["facets"]["held"]} == {"yes": 1, "no": 2}
    assert {c["value"]: c["count"] for c in whole["facets"]["ends"]}["none"] == 1

    grouped = await page.list(group="origin")
    assert grouped["group_counts"] == {"case": 1, "direct": 2}
    assert [row["origin"] for row in grouped["items"]] == ["case", "direct", "direct"]
    by_month = await page.list(group="month")
    assert by_month["items"][-1]["expires_at"] is None and by_month["group_counts"][""] == 1


async def test_who_may_change_is_the_same_on_the_row_and_on_the_risk(world: Any, page: _Page) -> None:
    _, entry = await _case_entry(world, "srv-a")
    direct = await _direct(world, ledger.named_item(B, ["lap-c"]))
    rows = {row["id"]: row["can_change"] for row in (await page.list(who="decide"))["items"]}
    assert rows == {str(entry.id): True, str(direct): False}
    for held, allowed in rows.items():
        one = await page.call(api.get_accepted_risk, uuid.UUID(held), who="decide")
        assert one["can_change"] is allowed
    assert not (await page.list(who="decide"))["can_add"]


async def test_the_risk_says_what_it_holds_and_what_is_still_reported(world: Any, page: _Page) -> None:
    _, entry = await _case_entry(world, "srv-a")
    held = world.signal("srv-a")
    await world.open(held)
    one = await page.call(api.get_accepted_risk, entry.id)
    listed = await page.held(entry.id)
    assert [s["id"] for s in listed["items"]] == [str(held.id)] and one["signals_held"] == listed["total"] == 1
    # The case has no source issue: its line reads the signal the entry reads (#6840).
    assert [item["reported_open"] for item in one["items"]] == [one["reported_open"]] == [1]


def test_a_signal_beside_its_issue_is_not_counted_twice() -> None:
    signal, issue = (SimpleNamespace(source=source, external_id="x") for source in ("signal", "opencti"))
    assert view.source_issues([signal, issue]) == [issue]
    assert view.source_issues([signal]) == [signal]


def test_the_notice_promises_a_reopened_case_only_when_there_is_one() -> None:
    direct, on_case = CtemAcceptedRisk(case_id=None), CtemAcceptedRisk(case_id=uuid.uuid4())
    assert "case" not in notice._what_happens([direct]) and "case" not in notice._what_happens([direct, direct])
    assert "its case reopens" in notice._what_happens([on_case])
    assert "their cases reopen" in notice._what_happens([direct, on_case])


async def test_adding_a_risk_says_first_what_it_reaches(world: Any, page: _Page) -> None:
    for host in ("srv-a", "lap-c"):
        await world.open(world.signal(host))
    everywhere = api.NewRiskImpact(covers=[api.CoveredItem(what=[A], everywhere=True)])
    read = await page.call(api.read_impact_of_new, everywhere)
    assert (read.reaches, read.held, read.widens) == (2, 0, True) and read.reaches_cases >= 1
    assert await _entries(world) == []


async def test_several_risks_change_at_once_and_each_refusal_is_said(world: Any, page: _Page) -> None:
    case_id, entry = await _case_entry(world, "srv-a")
    other = await _direct(world, ledger.named_item(B, ["lap-c"]))
    await world.open(world.signal("srv-a"))
    unknown = uuid.uuid4()
    ids = [unknown, other, entry.id]
    end: dict[str, Any] = {"ids": ids, "end": True}

    said = await page.call(api.read_bulk_impact, api.BulkChange(**end), who="decide")
    assert (said.changes, said.judged_again, said.reopens, said.cases) == (1, 1, 1, 1)
    # A change of date reopens nothing now, and says that a case will: only the entry of a case has one.
    dated = await page.call(api.read_bulk_impact, api.BulkChange(ids=[other, entry.id], no_end_date=True))
    assert (dated.changes, dated.reopens, dated.cases) == (2, 0, 1)
    assert [r.id for r in said.refused] == [str(unknown), str(other)]

    # A refusal rolls back its own entry only: the next one is still saved.
    done = await page.call(api.change_accepted_risks, api.BulkChangeRequest(**end, why="fixed"), who="decide")
    assert done.changed == [str(entry.id)] and [r.title for r in done.refused] == ["", "Accepted"]
    states = {row.id: ledger.status_of(row, NOW) for row in await _entries(world)}
    assert states == {entry.id: "ended", other: "active"}
    async with world.sessions() as session:
        assert (await session.get(CtemCase, case_id)).state == "new"


async def test_one_date_for_several_risks(world: Any, page: _Page) -> None:
    ids = [await _direct(world, ledger.named_item(cve, ["srv-a"])) for cve in (A, B)]
    until = NOW + timedelta(days=200)
    later = api.BulkChange(ids=ids, expires_at=until)
    said = await page.call(api.read_bulk_impact, later)
    assert (said.changes, said.judged_again, said.reopens, said.cases, said.widens) == (2, 0, 0, 0, True)
    await page.call(api.change_accepted_risks, api.BulkChangeRequest(**later.model_dump(), why="reviewed"))
    assert {row.expires_at for row in await _entries(world)} == {until}


async def test_a_signal_two_risks_hold_is_judged_again_once_when_both_end(world: Any, page: _Page) -> None:
    ids = [await _direct(world, ledger.named_item(A, places)) for places in (["srv-a"], [])]
    await world.open(world.signal("srv-a"))
    one = await page.call(api.read_bulk_impact, api.BulkChange(ids=ids[:1], end=True))
    both = await page.call(api.read_bulk_impact, api.BulkChange(ids=ids, end=True))
    assert (one.judged_again, both.judged_again) == (0, 1)


async def _held_many(world: Any, entry: uuid.UUID, cve: str, host: str, count: int, *, ago: int = 0) -> None:
    """*count* signals *entry* holds, last changed *ago* days before now, written as the gate writes them."""
    async with world.sessions() as session:
        for index in range(count):
            signal = world.signal(host, cve=cve, subject_ref=f"{cve}-{index:04d}")
            signal.state, signal.updated_at = "watchlist", NOW - timedelta(days=ago)
            signal.decision = {"reason_code": "accepted_same_devices", "reason_params": {"entry_id": str(entry)}}
            session.add(signal)
        await session.commit()


async def test_a_dialog_counts_the_signals_of_its_risk_whatever_the_others_hold(world: Any, page: _Page) -> None:
    few = await _direct(world, ledger.named_item(A, ["srv-a"]))
    many = await _direct(world, ledger.named_item(B, ["lap-c"]))
    # Older than the 510 of the other risk: a read of the latest 500 of the organization would not see them.
    await _held_many(world, few, A, "srv-a", 3, ago=10)
    await _held_many(world, many, B, "lap-c", 510)
    for risk, count in ((few, 3), (many, 510)):
        assert (await page.call(api.get_accepted_risk, risk))["signals_held"] == count
        read = await page.call(api.read_impact, risk, api.RiskChange(end=True))
        assert (read.held, read.judged_again, read.more) == (count, count, False)
    both = await page.call(api.read_bulk_impact, api.BulkChange(ids=[few, many], end=True))
    assert (both.judged_again, both.more) == (513, False)


async def test_a_cut_comparison_says_it_is_a_minimum(world: Any, page: _Page, monkeypatch: pytest.MonkeyPatch) -> None:
    risk = await _direct(world, ledger.named_item(A, ["srv-a"]))
    await _direct(world, ledger.named_item(A, ["lap-b"]))
    await _held_many(world, risk, A, "srv-a", 3)
    end = api.RiskChange(end=True)
    assert (await page.call(api.read_impact, risk, end)).model_dump(include={"judged_again", "more"}) == {
        "judged_again": 3, "more": False,
    }  # fmt: skip
    monkeypatch.setattr(edits, "COMPARED_MAX", 2)
    read = await page.call(api.read_impact, risk, end)
    assert (read.held, read.judged_again, read.more) == (3, 2, True)


async def test_a_signal_two_risks_hold_together_is_judged_again_when_either_ends(world: Any, page: _Page) -> None:
    ids = [
        await _direct(world, ledger.named_item(A, [host]), until=NOW + timedelta(days=days))
        for host, days in (("srv-a", 20), ("lap-b", 40))
    ]
    assert await world.open(world.signal("srv-a", "lap-b")) is None
    # It is counted on the first to end; the other one says it sends it back all the same.
    assert [(await page.call(api.get_accepted_risk, risk))["signals_held"] for risk in ids] == [1, 0]
    for risk in ids:
        assert (await page.call(api.read_impact, risk, api.RiskChange(end=True))).judged_again == 1


async def test_every_signal_held_is_reached_by_page_search_and_sort(world: Any, page: _Page) -> None:
    risk = await _direct(world, ledger.named_item(A, ["srv-a"]))
    await _held_many(world, risk, A, "srv-a", 25)
    seen: list[str] = []
    for offset in (0, 10, 20):
        read = await page.held(risk, sort="subject_ref", order="asc", offset=offset)
        assert read["total"] == 25
        seen += [row["subject_ref"] for row in read["items"]]
    assert seen == [f"{A}-{index:04d}" for index in range(25)]
    assert [row["subject_ref"] for row in (await page.held(risk, search="-0024"))["items"]] == [f"{A}-0024"]
    assert (await page.held(risk, search="%"))["total"] == 0
    await page.call(api.change_accepted_risk, risk, api.RiskChangeRequest(end=True, why="fixed"))
    assert await page.held(risk) == {"items": [], "total": 0}


@pytest.mark.parametrize("change", [{}, {"end": True, "no_end_date": True}])
def test_a_change_of_several_is_one_change(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="give them an end date"):
        api.BulkChange(ids=[uuid.uuid4()], **change)


async def test_what_it_covers_narrows_and_widens_with_the_rest_kept(world: Any, page: _Page) -> None:
    entry = await _direct(world, ledger.named_item(A, ["srv-a", "lap-b"]))
    taken = api.RiskChangeRequest(remove=api.RemovedItem(places=["lap-b"]), why="replaced")
    added = api.RiskChangeRequest(add=[api.CoveredItem(what=[B], places=["lap-c"])], why="same reason")
    assert not (await page.call(api.read_impact, entry, taken)).widens
    assert (await page.call(api.read_impact, entry, added)).widens
    for body in (taken, added):
        one = await page.call(api.change_accepted_risk, entry, body)
    assert one["cves"] == sorted([A, B]) and set(one["covers"]["names"]) == {"srv-a", "lap-c"}
    with pytest.raises(HTTPException) as refused:
        await page.call(api.read_impact, entry, api.RiskChange(remove=api.RemovedItem(what=["CVE-1999-0001"])))
    assert refused.value.status_code == 422


async def test_a_stale_read_saves_nothing(world: Any, page: _Page) -> None:
    entry = await _direct(world, ledger.named_item(A, ["srv-a"]))
    body = api.RiskChangeRequest(reason="new words", why="x", revision="earlier")
    with pytest.raises(HTTPException) as refused:
        await page.call(api.change_accepted_risk, entry, body)
    assert refused.value.status_code == 409


# ── the notice before the end ───────────────────────────────────────────


async def _told(world: Any, now: Any) -> int:
    async with world.sessions() as session:
        sent = await notice.tell_before_the_end(session, now=now)
        # The row's own clock is the real one; the notice is read back by it.
        for row in (await session.execute(select(Activity))).scalars():
            if row.extra_data and "at" not in row.extra_data:
                row.created_at, row.extra_data = now, {**row.extra_data, "at": now.isoformat()}
        await session.commit()
        return sent


async def _accepted_by(world: Any, person: uuid.UUID, *ends: int) -> list[uuid.UUID]:
    ids = [await _direct(world, ledger.named_item(A, ["srv-a"]), until=NOW + timedelta(days=d)) for d in ends]
    async with world.sessions() as session:
        for held in ids:
            (await session.get(CtemAcceptedRisk, held)).accepted_by_user_id = person
        await session.commit()
    return ids


@pytest.fixture
def silent(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(notify, "_notify_web", nothing)


async def test_a_person_is_told_once_of_all_that_end_together(world: Any, desk: Any, silent: None) -> None:
    ids = await _accepted_by(world, desk.people["admin"], 10, 25, 60)
    assert await _told(world, NOW) == 1
    async with world.sessions() as session:
        [row] = (await session.execute(select(Activity))).scalars().all()
        assert row.user_id == desk.people["admin"] and row.title.startswith("2 accepted risks end by")
        assert set(row.extra_data["accepted_risks"]) == {str(held) for held in ids[:2]}
        assert row.extra_data["path"].endswith(f"?ar_f_ends=30&ar_f_accepted_by={desk.people['admin']}")
        shown = feed.present_activity(row, flows_enabled=False)
        assert shown is not None and shown.route == row.extra_data["path"]
    # The second one enters its last two weeks: it was named already.
    assert await _told(world, NOW + timedelta(days=1)) == 0
    assert await _told(world, NOW + timedelta(days=15)) == 0
    assert await _told(world, NOW + timedelta(days=47)) == 1


async def test_a_risk_given_a_later_date_is_told_again(world: Any, desk: Any, silent: None) -> None:
    [held] = await _accepted_by(world, desk.people["admin"], 5)
    assert await _told(world, NOW) == 1
    async with world.sessions() as session:
        (await session.get(CtemAcceptedRisk, held)).expires_at = NOW + timedelta(days=12)
        await session.commit()
    assert await _told(world, NOW) == 1


async def test_nobody_without_access_is_told(world: Any, desk: Any, silent: None) -> None:
    await _accepted_by(world, desk.people["nobody"], 5)
    assert await _told(world, NOW) == 0
