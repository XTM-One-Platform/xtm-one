# SPDX-License-Identifier: Apache-2.0

"""#6840 on PostgreSQL: what the page of an accepted risk says is what was read, and what the entry holds never moves."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select

from app.api.v1 import ctem_accepted_risks as api
from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import acceptance_edit
from app.services.ctem.decisions import gate_answer as answers
from app.services.ctem.risks import accepted_risk_edit as edits
from app.services.ctem.risks import accepted_risk_fill as fill
from app.services.ctem.risks import accepted_risk_view as views
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.risks import corrected_reason
from app.services.ctem.scoping import acceptance_cover, acceptance_fill
from tests import test_ctem_accepted_risk_page_6744_postgres as pages
from tests import test_ctem_accepted_risk_tools_6744_postgres as agents
from tests import test_ctem_decision_devices_6703_postgres as devices
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

A, B, NOW = base.CVE, base.OTHER, base.NOW
world, desk, page = base.world, agents.desk, pages.page
_direct, _entries = agents._direct, agents._entries
CARD = "The host is isolated and a rule blocks the path."
ACCEPTED_AT = NOW - timedelta(days=2)


async def _accepted(world: Any, *hosts: str, key: str = "srv-a") -> tuple[uuid.UUID, str, CtemAcceptedRisk]:
    """A case accepted on the key of one device, whose signal names *hosts*, and its entry."""
    case_id = await devices._accept(world, *hosts, keys=[f"patch:asset/{key}"])
    async with world.sessions() as session:
        signal = (await session.execute(select(CtemSignal.id).where(CtemSignal.case_id == case_id))).scalar_one()
        session.add(CtemCaseIssue(case_id=case_id, source="signal", external_id=str(signal), open=True))
        await session.commit()
    [entry] = await _entries(world)
    return case_id, f"signal:{signal}", entry


def _issue(member: str, **facts: Any) -> SourceIssue:
    source, _, ref = member.partition(":")
    return SourceIssue(source=source, external_id=ref, name=A, cve=A, cves=(A,), **facts)


def _view(*issues: SourceIssue) -> Any:
    held = {issue.member_id: issue for issue in issues}
    return SimpleNamespace(issues=held, open_ids=set(held))


async def _row(world: Any, view: Any) -> dict[str, Any]:
    async with world.sessions() as session:
        rows, _ = await views.read_rows(session, world.org, "cyber", now=NOW, sees=lambda _m: True, view=view)
    return rows[0]


async def _passes(world: Any) -> None:
    async with world.sessions() as session:
        await ledger.settle(session, now=NOW)
        await fill.fill_policy(session, now=NOW)
        await acceptance_fill.fill_cases(session, now=NOW)
        await fill.correct_reason_sources(session, now=NOW)
        await ledger.complete_facts(session)
        await session.commit()


# ── known exploited ─────────────────────────────────────────────────────


async def test_a_flaw_flagged_since_is_shown_and_its_signal_still_goes_on(world: Any) -> None:
    _, member, entry = await _accepted(world, "srv-a")
    flagged = _view(_issue(member, kev=True, kev_cves=(A,)))
    for _ in range(2):
        assert (await _row(world, flagged))["known_exploited"] is True
        [now] = await _entries(world)
        # What was known at the acceptance is not today's flag: the signal that announces it is no known fact.
        assert now.facts == entry.facts and not (now.facts or {})["kev"]
        assert not ledger.weighs(ledger.entry_of(now), world.signal("srv-a", kev=True))
        assert ledger.weighs(ledger.entry_of(now), world.signal("srv-a"))
        await _passes(world)
    assert await world.open(world.signal("srv-a", kev=True)) is not None


async def test_facts_nobody_read_are_not_known_on_the_page_in_the_filter_and_for_an_agent(
    world: Any, page: Any, desk: Any
) -> None:
    _, _, entry = await _accepted(world, "srv-a")
    direct = await _direct(world, ledger.named_item(B, ["lap-c"]))
    for risk in (entry.id, direct):
        assert (await page.call(api.get_accepted_risk, risk))["known_exploited"] is None
        assert (await desk.call("get_ctem_accepted_risk", accepted_risk_id=str(risk)))["known_exploited"] is None
    for wanted, count in ((["unknown"], 2), (["no"], 0), (["yes"], 0), (["no", "unknown"], 2)):
        answer = await page.list(known_exploited=wanted)
        assert answer["total"] == count, wanted
    assert {c["value"]: c["count"] for c in answer["facets"]["known_exploited"]} == {"unknown": 2}


def _risk(*items: ledger.Item, kev: bool | None = False) -> tuple[CtemAcceptedRisk, list[ledger.Item]]:
    return CtemAcceptedRisk(facts={"kev": kev}), list(items)


@pytest.mark.parametrize(
    ("facts", "said"),
    [
        ({"kev": True, "kev_cves": (A,)}, True),
        ({"kev": False}, False),
        ({"kev": None, "unknown_cves": (A,)}, None),
    ],
    ids=["flagged", "read", "unread"],
)
def test_the_flag_is_the_one_the_case_page_counts(facts: dict[str, Any], said: bool | None) -> None:
    flags = views.exploited_flags([_issue("signal:x", **facts)], {A, B})
    assert views.known_exploited(*_risk(ledger.named_item(A, ["srv-a"])), flags) is said
    # One flaw read is not both: the other one is not known, unless the first says yes.
    both = [ledger.named_item(cve, ["srv-a"]) for cve in (A, B)]
    assert views.known_exploited(*_risk(*both), flags) is (True if said else None)


def test_a_flag_is_said_only_when_a_source_read_it() -> None:
    bare, scored = _issue("other:x"), _issue("other:x", cvss=7.5)
    assert views.exploited_flags([bare], {A}) == {} and views.exploited_flags([scored], {A}) == {A: False}
    assert views.known_exploited(*_risk(ledger.named_item(A, []), kev=True), {}) is True
    # A product covers flaws nobody listed.
    assert views.known_exploited(*_risk(ledger.named_item("Example Server", [])), {}) is None


# ── one line, and what is still reported ────────────────────────────────


@pytest.mark.parametrize("hosts", [("srv-a",), ("srv-a", "lap-b")], ids=["one device", "two devices"])
async def test_the_device_of_the_key_is_shown_once_and_covers_no_more(
    world: Any, page: Any, hosts: tuple[str, ...]
) -> None:
    _, member, entry = await _accepted(world, *hosts)
    assert len(entry.covers) == 2
    one = await page.call(api.get_accepted_risk, entry.id)
    [line] = one["items"]
    assert set(line["names"]) == set(hosts) and line["cves"] == [A]
    # A case with no source issue: the line reads the signal the entry reads.
    assert (line["reported_open"], line["reported_total"]) == (one["reported_open"], one["reported_total"]) == (1, 1)
    async with world.sessions() as session:
        closed = SimpleNamespace(issues={member: _issue(member)}, open_ids=set())
        assert await views.reported_items(session, entry, closed) == [(0, 1)]
    [now] = await _entries(world)
    assert (now.covers, now.recheck_at) == (entry.covers, entry.recheck_at)
    assert await world.open(world.signal("lap-c")) is not None


async def test_removing_a_device_removes_every_row_behind_the_line(world: Any, page: Any) -> None:
    _, _, entry = await _accepted(world, "srv-a", "lap-b")
    body = api.RiskChangeRequest(remove=api.RemovedItem(places=["srv-a"]), why="replaced")
    one = await page.call(api.change_accepted_risk, entry.id, body)
    assert [line["names"] for line in one["items"]] == [["lap-b"]]
    [now] = await _entries(world)
    assert [raw["names"] for raw in now.covers] == [["lap-b"]]


def test_only_a_row_another_one_says_whole_is_left_out() -> None:
    def row(*names: str, cves: tuple[str, ...] = (A,), **over: Any) -> dict[str, Any]:
        return {"cves": list(cves), "names": list(names), "where": "devices", **over}

    key: dict[str, Any] = {"subjects": [["asset", "srv-a"]]}
    assert views.lines_of([row("srv-a", **key), row("SRV-A", "lap-b")]) == [[1, 0]]
    assert views.lines_of([row("srv-a"), row("srv-a")]) == [[0, 1]]
    for other in (
        row("lap-c", **key), row("srv-a", cves=(A, B)), row("srv-a", where="place"), row("srv-a", ids=["x"]),
        row("srv-a", subjects=[["threat", "x"]]), row("srv-a", cves=(), subjects=[["asset", "srv-a"]]),
        row(cves=(), where="no_device", issues=["other:1"]),
    ):  # fmt: skip
        assert views.lines_of([row("srv-a", "lap-b"), other]) == [[0], [1]], other
    assert views.lines_of([]) == []


async def test_a_line_of_another_flaw_does_not_read_the_signal(world: Any) -> None:
    _, member, entry = await _accepted(world, "srv-a")
    entry.covers = [*entry.covers, ledger.stored_item(ledger.named_item(B, ["srv-a"]))]
    async with world.sessions() as session:
        assert await views.reported_items(session, entry, _view(_issue(member))) == [(1, 1), None]


# ── whose words the reason is ───────────────────────────────────────────


async def _moved(world: Any, case_id: uuid.UUID, *later: tuple[str, str], reason: str = CARD) -> None:
    """The case accepted by a person on its page, then the events *later*, an hour apart."""
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        case.accepted_reason = reason
        person = str(case.owner_user_id)
        said = [("state", "Accept the risk"), *later]
        for hours, (kind, text) in enumerate(said):
            session.add(
                CtemCaseEvent(
                    case_id=case_id, actor="system" if kind == "note" else person, kind=kind, reason=text,
                    to_value="accepted_risk" if kind == "state" else None, at=ACCEPTED_AT + timedelta(hours=hours),
                )
            )  # fmt: skip
        await session.commit()


NOTE = ("note", corrected_reason.REASON_CORRECTED_NOTE.format(reason=CARD))
HISTORIES = [
    pytest.param([NOTE], CARD, "card", id="corrected"),
    pytest.param([NOTE, ("accepted_reason", "My own words")], "My own words", "person", id="edited since"),
    pytest.param([("note", "Another note")], CARD, "person", id="another note"),
    pytest.param([NOTE, ("state", "Accepted again")], CARD, "person", id="accepted again"),
]


@pytest.mark.parametrize(("later", "reason", "source"), HISTORIES)
async def test_the_reason_the_card_proposed_is_the_card_s(world: Any, later: Any, reason: str, source: str) -> None:
    case_id, _, _ = await _accepted(world, "srv-a")
    await _moved(world, case_id, *later, reason=reason)
    async with world.sessions() as session:
        await session.execute(delete(CtemAcceptedRisk))
        await acceptance_fill.fill_cases(session, now=NOW)
        await session.commit()
    [entry] = await _entries(world)
    assert (entry.reason, entry.reason_source) == (reason, source)


HELD = ("covers", "keys", "facts", "recheck_at", "expires_at", "owner_user_id", "owner_group_id", "owner_name", "reason",
        "accepted_by_user_id", "accepted_at", "accepted_via", "to_confirm", "ended_at")  # fmt: skip


async def _answers(world: Any) -> list[Any]:
    """What the entry says of a signal it holds, of one with a new fact, of another device and of another flaw."""
    out: list[Any] = []
    async with world.sessions() as session:
        [entry] = await ledger.entries_in_force(session, world.org, "cyber", now=NOW)
        case = await session.get(CtemCase, entry.case_id)
        for signal in (
            world.signal("srv-a"), world.signal("srv-a", kev=True), world.signal("lap-c"), world.signal("srv-a", cve=B),
        ):  # fmt: skip
            read = await acceptance_cover.covering(session, signal, vertical="cyber", now=NOW)
            out.append((ledger.weighs(entry, signal), [e.id for e in read.held], await acceptance_cover.takes(session, case, signal, now=NOW)))  # fmt: skip
    return out


@pytest.mark.parametrize(("later", "reason", "source"), HISTORIES)
async def test_the_correction_pass_changes_whose_words_alone_and_once(
    world: Any, later: Any, reason: str, source: str
) -> None:
    case_id, _, entry = await _accepted(world, "srv-a", "lap-b")
    await _moved(world, case_id, *later, reason=reason)
    async with world.sessions() as session:
        row = await session.get(CtemAcceptedRisk, entry.id)
        row.reason, row.reason_source = reason, "person"
        await session.commit()
    [before], held = await _entries(world), await _answers(world)
    await _passes(world)
    [after] = await _entries(world)
    assert after.reason_source == source
    assert [getattr(after, name) for name in HELD] == [getattr(before, name) for name in HELD]
    assert await _answers(world) == held == [(True, [entry.id], True), (False, [], False)] + [(True, [], False)] * 2
    await _passes(world)
    [again] = await _entries(world)
    assert (again.history, again.updated_at) == (after.history, after.updated_at)


async def test_a_reason_a_person_changed_in_the_ledger_is_kept(world: Any) -> None:
    case_id, _, entry = await _accepted(world, "srv-a")
    await _moved(world, case_id, NOTE)
    async with world.sessions() as session:
        row = await session.get(CtemAcceptedRisk, entry.id)
        for words in ("My own words", CARD):
            accepted = ledger.Acceptance(by=uuid.uuid4(), at=NOW, reason_source="person")
            await acceptance_edit.apply(
                session, row, edits.Change(reason=words), actor=str(accepted.by), actor_kind="user",
                accepted=accepted, why="clearer", now=NOW,
            )  # fmt: skip
        await session.commit()
        assert await fill.correct_reason_sources(session, now=NOW) == 0


@pytest.mark.parametrize("changed", [False, True], ids=["as recorded", "edited since"])
async def test_a_reason_corrected_after_its_entry_was_written_is_corrected_on_both(
    world: Any, desk: Any, changed: bool
) -> None:
    label = "Accept the risk with a review in 90 days"
    case_id, _, entry = await _accepted(world, "srv-a")
    async with world.sessions() as session:
        case, row = await session.get(CtemCase, case_id), await session.get(CtemAcceptedRisk, entry.id)
        case.accepted_reason, row.reason, row.reason_source = label, "My words" if changed else label, "person"
        await session.commit()
    item = uuid.UUID(await desk.answered(case_id, option="accept_90d"))
    ask = {"question": "Accept?", "context": CARD, "options": [{"key": "accept_90d", "label": label}]}
    async with world.sessions() as session:
        from app.models.decision import Decision

        decision = (await session.execute(select(Decision).where(Decision.source_id == item))).scalar_one()
        decision.ask = ask
        await session.commit()
        case = await session.get(CtemCase, case_id)
        assert await answers._correct_accepted_reason(session, case, [], now=NOW)
        await session.commit()
        assert not await answers._correct_accepted_reason(session, case, [], now=NOW)
        assert case.accepted_reason == CARD
    [now] = await _entries(world)
    assert (now.reason, now.reason_source) == (("My words", "person") if changed else (CARD, "card"))
    assert (now.covers, now.recheck_at, now.expires_at) == (entry.covers, entry.recheck_at, entry.expires_at)
