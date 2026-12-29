# SPDX-License-Identifier: Apache-2.0

"""#6744 on PostgreSQL: the agents read the accepted-risk ledger, accept less alone, and more on a person's answer."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.agent import Agent
from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.decision import Decision
from app.models.group import Group, GroupMember
from app.models.role import GroupRole, Role
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import capabilities as caps
from app.services.builtin_tools import ctem_accepted_risks as tools
from app.services.ctem.cases import view_generation
from app.services.ctem.risks import accepted_risk_edit as edits
from app.services.ctem.risks import accepted_risks as ledger
from tests import test_ctem_accepted_risk_ledger_6744_postgres as entries
from tests import test_ctem_decision_devices_6703_postgres as devices
from tests import test_ctem_settled_devices_6685_postgres as base

pytestmark = pytest.mark.integration

A, B, NOW, UNTIL = base.CVE, base.OTHER, base.NOW, entries.UNTIL
world = base.world
_direct, _entries = entries._direct, entries._entries


class _Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> Any:
        return NOW


class _Desk:
    """The tools as an agent calls them, for a person of each right."""

    def __init__(self, world: Any, agent: uuid.UUID, people: dict[str, uuid.UUID]) -> None:
        self.world, self.agent, self.people = world, agent, people

    async def call(self, tool: str, *, who: str = "admin", **args: Any) -> Any:
        _, executor = tools.build_accepted_risk_tools(user_id=str(self.people[who]), agent_id=str(self.agent))
        handler = executor.handler(tool)
        assert handler is not None
        said = str(await handler(**args))
        return json.loads(said) if said.startswith("{") else said

    async def answered(
        self,
        ref: uuid.UUID,
        *,
        by: str | None = "admin",
        option: str = "accept_risk",
        gate: str = "accept-risk",
        payload: dict[str, Any] | None = None,
        **said: Any,
    ) -> str:
        """A decision on *ref*, answered with *option* by a person, or still open (*by* ``None``)."""
        answer = {"option": option, "label": option.replace("_", " ").capitalize(), **said}
        person = self.people[by] if by else None
        async with self.world.sessions() as session:
            item = WorkItem(
                title="Accept?",
                user_id=self.people["admin"],
                correlation_key=f"ctem:{gate}:{ref}",
                status="open",
                payload={**(payload or {}), **({"answer": answer} if by else {})},
            )
            session.add(item)
            await session.flush()
            session.add(
                Decision(
                    source_type="work_item",
                    source_id=item.id,
                    kind="work_item",
                    recipient="admins",
                    status="answered" if by else "open",
                    answer=answer if by else None,
                    answered_by=person,
                    answered_at=NOW if by else None,
                )
            )
            await session.commit()
            return str(item.id)


@pytest.fixture
async def desk(world: Any, monkeypatch: pytest.MonkeyPatch) -> _Desk:
    people: dict[str, uuid.UUID] = {}
    async with world.sessions() as session:
        # The default role carries no CTEM right here.
        session.add(
            Role(name="Default", capabilities=["chat.use"], builtin_key=caps.DEFAULT_KEY, platform_default=True)
        )
        for name in ("admin", "decide", "nobody"):
            user = User(
                email=f"{name}@example.com", full_name=name.title(), role="admin" if name == "admin" else "user"
            )
            session.add(user)
            await session.flush()
            people[name] = user.id
        group, role = Group(name="Deciders"), Role(name="Decide", capabilities=["ctem.cases.view", "ctem.cases.decide"])
        agent = Agent(name="CTEM loop", slug="ctem-loop-test", user_id=people["admin"])
        session.add_all([group, role, agent])
        await session.flush()
        session.add_all(
            [GroupMember(group_id=group.id, user_id=people["decide"]), GroupRole(group_id=group.id, role_id=role.id)]
        )
        await session.commit()
        agent_id = agent.id
    monkeypatch.setattr("app.core.database.async_session", world.sessions)
    monkeypatch.setattr(tools, "datetime", _Clock)
    # No cache: each read builds the view of its person, and no right of another test is kept.
    monkeypatch.setattr(view_generation, "redis", AsyncMock(return_value=None))
    caps.invalidate_cache()
    return _Desk(world, agent_id, people)


async def _case_entry(world: Any, *hosts: str) -> tuple[uuid.UUID, CtemAcceptedRisk]:
    """An accepted case whose signal a person sees, and its entry."""
    case_id = await devices._accept(world, *hosts)
    async with world.sessions() as session:
        held = (await session.execute(select(CtemSignal.id).where(CtemSignal.case_id == case_id))).scalar_one()
        session.add(CtemCaseIssue(case_id=case_id, source="signal", external_id=str(held), open=True))
        await session.commit()
    [entry] = await _entries(world)
    return case_id, entry


# ── reading ─────────────────────────────────────────────────────────────


async def test_the_list_finds_precedents_by_flaw_place_and_end(world: Any, desk: _Desk) -> None:
    case_id, entry = await _case_entry(world, "srv-a", "lap-b")
    await world.open(world.signal("srv-a"))
    await _direct(world, ledger.named_item("Example Server", []), until=None)
    soon = await _direct(world, ledger.named_item(B, ["lap-c"]), until=NOW + timedelta(days=3))
    page = await desk.call(tools.LIST_TOOL)
    assert (page["total"], page["hidden"], page["next_offset"]) == (3, 0, None)
    assert page["accepted_risks"][0]["id"] == str(soon)
    for wanted, count in (
        ({"what": A.lower()}, 1), ({"what": "example server"}, 1), ({"what": "Example"}, 0),
        # An entry that covers everywhere covers that device too.
        ({"place": "SRV-A"}, 2), ({"place": "lap-c"}, 2), ({"case_id": str(case_id)}, 1),
        ({"expires_before": f"{NOW + timedelta(days=30):%Y-%m-%d}"}, 1), ({"status": ["ended"]}, 0),
        ({"search": "example"}, 1),
    ):  # fmt: skip
        assert (await desk.call(tools.LIST_TOOL, **wanted))["total"] == count, wanted
    assert (await desk.call(tools.LIST_TOOL, limit=2))["next_offset"] == 2
    assert "must be a day" in await desk.call(tools.LIST_TOOL, expires_before="soon")
    whole = await desk.call(tools.GET_TOOL, accepted_risk_id=str(entry.id))
    assert whole["reason"] == "compensating control" and whole["case"]["id"] == str(case_id)
    assert whole["signals_held"] == 1 and [s["subject_ref"] for s in whole["signals"]] == [A]
    assert whole["change_refusal"] is None


async def test_a_product_says_that_it_covers_future_flaws(world: Any, desk: _Desk) -> None:
    product = await _direct(world, ledger.named_item("Example Server", []))
    flaw = await _direct(world, ledger.named_item(A, []))
    assert (await desk.call(tools.GET_TOOL, accepted_risk_id=str(product)))["note"] == tools.FUTURE_FLAWS
    assert "note" not in await desk.call(tools.GET_TOOL, accepted_risk_id=str(flaw))


async def test_a_person_without_ctem_access_reads_and_changes_nothing(world: Any, desk: _Desk) -> None:
    entry = await _direct(world, ledger.named_item(A, ["srv-a"]))
    one = {"accepted_risk_id": str(entry)}
    for tool, args in ((tools.LIST_TOOL, {}), (tools.GET_TOOL, one), (tools.UPDATE_TOOL, {**one, "end": True})):
        assert (await desk.call(tool, who="nobody", **args)).startswith("Refused:")
    [row] = await _entries(world)
    assert row.ended_at is None


async def test_an_entry_of_another_vertical_is_not_found(world: Any, desk: _Desk) -> None:
    entry = await _direct(world, ledger.named_item(A, []), vertical="fraud")
    assert await desk.call(tools.GET_TOOL, accepted_risk_id=str(entry)) == tools.NOT_FOUND
    assert await desk.call(tools.UPDATE_TOOL, accepted_risk_id=str(entry), reason="x", end=True) == tools.NOT_FOUND
    assert (await desk.call(tools.LIST_TOOL))["total"] == 0


# ── accepting less: the agent alone ─────────────────────────────────────


async def test_an_agent_ends_an_entry_with_its_reason_and_its_case_reopens(world: Any, desk: _Desk) -> None:
    case_id, entry = await _case_entry(world, "srv-a")
    await world.open(world.signal("srv-a"))
    one = {"accepted_risk_id": str(entry.id), "end": True}
    assert "reason is needed" in await desk.call(tools.UPDATE_TOOL, who="decide", **one)
    read = await desk.call(tools.UPDATE_TOOL, who="decide", reason="patched", dry_run=True, **one)
    assert read["impact"]["signals_judged_again"] == 1 and read["needs_a_persons_answer"] is False
    [row] = await _entries(world)
    assert row.ended_at is None
    done = await desk.call(tools.UPDATE_TOOL, who="decide", reason="patched", **one)
    assert done["status"] == "ended" and done["impact"] == read["impact"]
    assert done["impact"]["case_reopened"] == str(case_id)
    async with world.sessions() as session:
        assert (await session.get(CtemCase, case_id)).state == "new"
    [row] = await _entries(world)
    assert row.reason == "compensating control" and row.history[-1]["reason"] == "patched"
    # The history names the agent, and the page says an agent did it.
    listed = await desk.call(tools.LIST_TOOL)
    assert listed["counts"]["ended"] == 1
    whole = await desk.call(tools.GET_TOOL, accepted_risk_id=str(entry.id))
    assert whole["history"][-1]["actor_name"] == "CTEM loop"


async def test_an_agent_narrows_and_shortens_alone(world: Any, desk: _Desk) -> None:
    entry = await _direct(world, ledger.named_item(A, ["srv-a", "lap-b"]), ledger.named_item(B, ["srv-a"]))
    one = {"accepted_risk_id": str(entry), "reason": "not the same risk"}
    await desk.call(tools.UPDATE_TOOL, remove={"what": [A], "places": ["LAP-B"]}, **one)
    [row] = await _entries(world)
    held = [ledger.item_of(raw) for raw in row.covers]
    assert {(tuple(sorted(i.cves)), i.devices.names) for i in held} == {((A,), ("srv-a",)), ((B,), ("srv-a",))}
    await desk.call(tools.UPDATE_TOOL, remove={"what": [B]}, expires_at="2027-01-15", **one)
    [row] = await _entries(world)
    assert [i["cves"] for i in row.covers] == [[A]] and f"{row.expires_at:%Y-%m-%d}" == "2027-01-15"
    for absent in ({"what": ["CVE-2026-9999"]}, {"places": ["lap-d"]}):
        assert "Not in this accepted risk" in await desk.call(tools.UPDATE_TOOL, remove=absent, **one)
    assert "Nothing to change" in await desk.call(tools.UPDATE_TOOL, **one)


async def test_an_operator_changes_the_entries_of_cases_only(world: Any, desk: _Desk) -> None:
    direct = await _direct(world, ledger.named_item(A, ["srv-a"]))
    said = await desk.call(tools.UPDATE_TOOL, who="decide", accepted_risk_id=str(direct), reason="x", end=True)
    assert edits.ADMIN_ONLY in said
    whole = await desk.call(tools.GET_TOOL, who="decide", accepted_risk_id=str(direct))
    assert whole["change_refusal"] == edits.ADMIN_ONLY


# ── accepting more: a person's answer ───────────────────────────────────


@pytest.mark.parametrize(
    "more",
    [
        pytest.param({"expires_at": "2027-12-31"}, id="later"),
        pytest.param({"no_end_date": True}, id="none"),
        pytest.param({"add": [{"what": [A], "places": ["lap-d"]}]}, id="device"),
        pytest.param({"add": [{"what": [B], "places": ["srv-a"]}]}, id="flaw"),
    ],
)
async def test_an_agent_alone_never_accepts_more(world: Any, desk: _Desk, more: dict[str, Any]) -> None:
    case_id, entry = await _case_entry(world, "srv-a")
    one = {"accepted_risk_id": str(entry.id), "reason": "still needed", **more}
    said = await desk.call(tools.UPDATE_TOOL, **one)
    assert f"ctem:accept-risk:{case_id}" in said and "Nothing was changed" in said
    assert (await desk.call(tools.UPDATE_TOOL, dry_run=True, **one))["needs_a_persons_answer"] is True
    opened = await desk.answered(case_id, by=None)
    another = await desk.answered(uuid.uuid4())
    declined = await desk.answered(case_id, option="decline")
    for item in (opened, another, declined, "not-an-id"):
        said = await desk.call(tools.UPDATE_TOOL, decision_item_id=item, **one)
        assert isinstance(said, str), item
    [row] = await _entries(world)
    assert row.expires_at == UNTIL and len(row.history) == len(entry.history)


async def test_an_answer_extends_the_entry_once_in_the_person_s_name(world: Any, desk: _Desk) -> None:
    case_id, entry = await _case_entry(world, "srv-a")
    item = await desk.answered(case_id, by="decide", accepted_until="2027-06-30T23:59:59+00:00")
    one = {"accepted_risk_id": str(entry.id), "reason": "extended by its owner", "decision_item_id": item}
    said = await desk.call(tools.UPDATE_TOOL, who="decide", expires_at="2027-07-31", **one)
    assert "until 2027-06-30" in said
    done = await desk.call(tools.UPDATE_TOOL, who="decide", expires_at="2027-06-30", **one)
    assert done["expires_at"].startswith("2027-06-30")
    [row] = await _entries(world)
    assert row.reason == "compensating control"
    last = row.history[-1]
    assert (last["actor"], last["agent"], last["decision"]) == (str(desk.people["decide"]), str(desk.agent), item)
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        assert case.accepted_until == row.expires_at and case.state == "accepted_risk"
    said = await desk.call(tools.UPDATE_TOOL, who="decide", add=[{"what": [B], "places": ["srv-a"]}], **one)
    assert "applied already" in said


async def test_one_grouped_review_answers_for_every_entry_it_lists(world: Any, desk: _Desk) -> None:
    listed = [await _direct(world, ledger.named_item(cve, ["srv-a"])) for cve in (A, B)]
    other = await _direct(world, ledger.named_item(A, ["lap-c"]))
    item = await desk.answered(
        listed[0],
        accepted_until="2027-06-30T23:59:59+00:00",
        payload={"accepted_risk_ids": [str(risk) for risk in listed]},
    )
    change = {"reason": "reviewed", "expires_at": "2027-06-30", "decision_item_id": item}
    for risk in listed:
        assert (await desk.call(tools.UPDATE_TOOL, accepted_risk_id=str(risk), **change))["status"] == "active"
    assert isinstance(await desk.call(tools.UPDATE_TOOL, accepted_risk_id=str(other), **change), str)


async def test_the_person_who_answered_must_hold_the_right(world: Any, desk: _Desk) -> None:
    entry = await _direct(world, ledger.named_item(A, ["srv-a"]))
    item = await desk.answered(entry, by="decide", no_end_date=True)
    said = await desk.call(
        tools.UPDATE_TOOL, accepted_risk_id=str(entry), reason="x", no_end_date=True, decision_item_id=item
    )
    assert "Refused for the person who answered" in said


async def test_a_risk_outside_a_case_is_recorded_from_an_answer_once(world: Any, desk: _Desk) -> None:
    item = await desk.answered(uuid.uuid4(), text="Fine for the lab machines until June")
    covers = [{"what": [A, "Example Server"], "places": ["srv-a"]}]
    new: dict[str, Any] = {
        "decision_item_id": item,
        "title": "Lab machines",
        "covers": covers,
        "expires_at": "2027-06-30",
    }
    assert edits.ADMIN_ONLY in await desk.call(tools.RECORD_TOOL, who="decide", **new)
    for vague in ([{"what": [A]}], [{"what": [A], "places": ["srv-a"], "everywhere": True}], []):
        assert isinstance(await desk.call(tools.RECORD_TOOL, **{**new, "covers": vague}), str)
    assert await _entries(world) == []
    made = await desk.call(tools.RECORD_TOOL, **new)
    assert made["reason"] == "Fine for the lab machines until June" and made["note"] == tools.FUTURE_FLAWS
    [row] = await _entries(world)
    assert (row.origin, row.accepted_via, row.accepted_by_user_id) == ("direct", "agent", desk.people["admin"])
    assert str(row.id) in await desk.call(tools.RECORD_TOOL, **new)
    assert len(await _entries(world)) == 1
    assert await world.open(world.signal("srv-a")) is None
    assert await world.open(world.signal("lap-b")) is not None


def test_no_argument_rewrites_a_person_s_words() -> None:
    definitions, _ = tools.build_accepted_risk_tools(user_id=str(uuid.uuid4()), agent_id="")
    by_name = {d.name: d for d in definitions}
    assert "reason" not in by_name[tools.RECORD_TOOL].input_schema["properties"]
    assert set(tools.LOOP_TOOL_NAMES) == set(by_name) - {tools.RECORD_TOOL}
