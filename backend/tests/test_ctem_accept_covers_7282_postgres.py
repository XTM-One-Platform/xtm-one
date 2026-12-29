# SPDX-License-Identifier: Apache-2.0

"""#7282 on PostgreSQL: accepting a risk covers what its decision card listed, and the card says what that is.

The cards are filed and answered through the work item service, on real signals, cases and inventory rows.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.models import decision_hooks
from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.decision import Decision
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import ctem_accepted_risks as ledger
from app.services import ctem_case_loop as loop
from app.services import ctem_cases_store as store
from app.services import ctem_gate_answer as answers
from app.services import ctem_scope_gate_store as gate_store
from app.services import decision_router, work_item
from app.services.company_managed_writes import agent_writer
from tests import test_ctem_settled_devices_6685_postgres as base
from tests.test_work_item_workspace_scope_postgres import _make_agent, _make_user, _pointed_at_db

pytestmark = pytest.mark.integration

A, B = base.CVE, base.OTHER
UNTIL = (datetime.now(UTC) + timedelta(days=60)).date().isoformat()
ACCEPT = {"key": "A", "label": "Accept the risk", "effect": "The case closes.", "accepted_until": UNTIL}
PATCH = {"key": "B", "label": "Patch now", "effect": "The patch is planned."}
CONTEXT = "The server srv-a runs the old release. It is isolated."
FOUR = ("srv-a", "lap-c", "lap-d", "new-e")
REMEDIATION_ASK = {
    "question": "Which remediation?",
    "context": CONTEXT,
    "options": [{"key": "accept_risk", "label": "Accept the risk"}, PATCH],
    "recommendation": "B",
}
THREAT: dict[str, Any] = {
    "trigger_path": "relevant_threat", "subject_kind": "threat", "subject_ref": "threat-1", "subject_label": "Emotet",
    "evidence": {"cve_id": None},
}  # fmt: skip
THREAT_KEYS = ["manual:threat/threat-1"]
world = base.world


@pytest.fixture(autouse=True)
async def _platform(world: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    async def evaluate(_db: Any, row: CtemSignal, **_: Any) -> None:
        row.state = "confirmed"
        row.decision = {"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 168, "scope": {}}

    monkeypatch.setattr(gate_store, "evaluate", evaluate)
    decision_hooks._HAS_TABLE.clear()
    async with world.sessions() as session:
        world.person = (await _make_user(session, email="person@example.com")).id
        agent = await _make_agent(session)
        agent.user_id = world.person
        world.agent = agent.id
        await session.commit()
    async with _pointed_at_db(world.sessions):
        yield
    decision_hooks._HAS_TABLE.clear()


async def _join(world: Any, case_id: uuid.UUID, *hosts: str, is_open: bool = True, **over: Any) -> uuid.UUID:
    """A signal of its own on *hosts*, a member of the case."""
    async with world.sessions() as session:
        signal = world.signal(*hosts, case_id=case_id, **{"state": "case_opened", **over})
        session.add(signal)
        await session.flush()
        session.add(CtemCaseIssue(case_id=case_id, source="signal", external_id=str(signal.id), open=is_open))
        await session.commit()
        held: uuid.UUID = signal.id
        return held


async def _case(world: Any, *hosts: str, keys: list[str] | None = None, **over: Any) -> uuid.UUID:
    """A case whose signals each name one of *hosts*, or no device at all."""
    async with world.sessions() as session:
        case = CtemCase(
            organization_id=world.org,
            vertical="cyber",
            title="Patch it",
            remediation_kind="patch",
            keys=keys or [f"patch:vulnerability/{over.get('cve', A).lower()}"],
            state="waiting_decision",
            state_since=base.NOW,
        )
        session.add(case)
        await session.commit()
        held: uuid.UUID = case.id
    for host in hosts:
        await _join(world, held, host, **over)
    if not hosts:
        await _join(world, held, **over)
    return held


def _ask(**over: Any) -> dict[str, Any]:
    ask = {"question": "Accept the risk?", "context": CONTEXT, "options": [ACCEPT, PATCH], "recommendation": "A"}
    return {**ask, **over}


async def _file(world: Any, case_id: uuid.UUID, ask: dict[str, Any] | None = None, prefix: str = "accept-risk") -> Any:
    return await work_item.create_work_item(
        user_id=str(world.person),
        title="Accept the risk?",
        description="brief",
        owner_agent_id=str(world.agent),
        correlation_key=f"ctem:{prefix}:{case_id}",
        needs_human=True,
        ask=ask or _ask(),
        writer=agent_writer(is_company_managed=False, agent_id=world.agent),
    )


async def _rewrite(world: Any, item: str, **fields: Any) -> Any:
    writer = agent_writer(is_company_managed=False, agent_id=world.agent)
    return await work_item.update_work_item(item, user_id=str(world.person), writer=writer, **fields)


async def _answer(world: Any, item: str, option: str = "A", **over: Any) -> None:
    async with world.sessions() as session:
        person = await session.get(User, world.person)
        await decision_router.answer_decision(session, f"work_item:{item}", person, option=option, **over)
        await session.commit()


async def _entry(world: Any) -> CtemAcceptedRisk:
    async with world.sessions() as session:
        query = select(CtemAcceptedRisk).where(CtemAcceptedRisk.ended_at.is_(None))
        entry: CtemAcceptedRisk = (await session.execute(query)).scalar_one()
        return entry


def _pairs(entry: CtemAcceptedRisk) -> set[tuple[str, str]]:
    return {
        (cve, name) for raw in entry.covers for cve in raw.get("cves", []) for name in raw.get("names") or ["no device"]
    }


def _on(cve: str, *hosts: str) -> set[tuple[str, str]]:
    return {(cve, host) for host in hosts}


async def _left(world: Any, case_id: uuid.UUID) -> tuple[set[uuid.UUID], list[str]]:
    """The signals sent back, and what the case history says of them."""
    async with world.sessions() as session:
        gone = await session.execute(select(CtemSignal.id).where(CtemSignal.case_id.is_(None)))
        notes = await session.execute(
            select(CtemCaseEvent.reason).where(
                CtemCaseEvent.case_id == case_id, CtemCaseEvent.reason.endswith(store.NOT_LISTED_NOTE)
            )
        )
        return set(gone.scalars()), [str(note) for note in notes.scalars()]


def _line(ask: dict[str, Any]) -> str:
    [line] = [x for x in ask["context"].splitlines() if x.startswith("Accepting covers")]
    return str(line)


@pytest.mark.parametrize(
    ("prefix", "ask", "option"),
    [("accept-risk", None, "A"), ("remediation", REMEDIATION_ASK, "accept_risk")],
    ids=["accept card", "remediation card"],
)
async def test_the_card_lists_the_devices_and_the_entry_covers_them_alone(
    world: Any, prefix: str, ask: Any, option: str
) -> None:
    """Acceptance tests 1 to 4: the card names one device of four, and a fifth joins before the answer."""
    case_id = await _case(world, *FOUR)
    item = await _file(world, case_id, ask, prefix)
    assert _line(item["ask"]) == "Accepting covers 4 devices: lap-c, lap-d, new-e, srv-a."
    assert item["ask"]["context"].startswith("The server srv-a runs the old release.")
    assert any("4 devices: lap-c, lap-d, new-e, srv-a" in warning for warning in item["warnings"])
    async with world.sessions() as session:
        decision = (await session.execute(select(Decision))).scalar_one()
        assert decision.ask["context"] == item["ask"]["context"], "every channel shows the decision's own ask"

    fifth = await _join(world, case_id, "lap-b")
    await _answer(world, item["id"], option)
    entry = await _entry(world)
    assert _pairs(entry) == _on(A, *FOUR) and entry.decision_item_id == uuid.UUID(item["id"])
    gone, notes = await _left(world, case_id)
    assert gone == {fifth} and notes == [f"{A} on lap-b: {store.NOT_LISTED_NOTE}"]
    async with world.sessions() as session:
        again = await session.get(CtemSignal, fifth)
        opened = await loop.open_from_signal(session, again, now=datetime.now(UTC))
        assert opened is not None and opened.id != case_id
        same = world.signal("srv-a")
        session.add(same)
        await session.flush()
        assert await loop.open_from_signal(session, same, now=datetime.now(UTC)) is None


async def test_a_new_flaw_on_a_listed_device_is_left_out(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id)
    assert _line(item["ask"]) == "Accepting covers 1 device: srv-a."
    other = await _join(world, case_id, "srv-a", cve=B)
    await _answer(world, item["id"])
    assert _pairs(await _entry(world)) == _on(A, "srv-a")
    assert (await _left(world, case_id))[0] == {other}


async def test_several_flaws_are_named_and_each_stays_on_its_device(world: Any) -> None:
    case_id = await _case(world, "srv-a", keys=["k"])
    await _join(world, case_id, "lap-c", cve=B)
    item = await _file(world, case_id)
    assert _line(item["ask"]) == (
        f"Accepting covers 2 devices and 2 flaws. 2 devices: lap-c, srv-a. 2 flaws: {A}, {B}."
    )
    crossed = await _join(world, case_id, "srv-a", cve=B)
    await _answer(world, item["id"])
    assert _pairs(await _entry(world)) == {(A, "srv-a"), (B, "lap-c")}
    assert (await _left(world, case_id))[0] == {crossed}


async def test_what_left_the_case_is_not_accepted(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    gone = await _join(world, case_id, "lap-c", cve=B)
    item = await _file(world, case_id)
    async with world.sessions() as session:
        signal = await session.get(CtemSignal, gone)
        signal.case_id, signal.state = None, "discarded"
        await session.commit()
    await _answer(world, item["id"])
    assert _pairs(await _entry(world)) == _on(A, "srv-a")


async def test_a_listed_signal_that_names_one_more_device_keeps_its_listed_part(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id)
    async with world.sessions() as session:
        [signal] = (await session.execute(select(CtemSignal))).scalars()
        signal.evidence = {**signal.evidence, "hostnames": ["srv-a", "lap-c"]}
        wider = signal.id
        await session.commit()
    await _answer(world, item["id"])
    assert _pairs(await _entry(world)) == _on(A, "srv-a")
    gone, notes = await _left(world, case_id)
    assert gone == {wider} and notes == [f"{A} on lap-c: {store.NOT_LISTED_NOTE}"]


@pytest.mark.parametrize("unreadable", [False, True], ids=["inventory read", "inventory not read"])
async def test_a_device_under_its_other_name_is_the_listed_one(world: Any, unreadable: bool) -> None:
    case_id = await _case(world, "lap-b")
    item = await _file(world, case_id)
    other = await _join(world, case_id, "LAP-B.corp.example")
    world.unreadable = unreadable
    await _answer(world, item["id"])
    assert (await _left(world, case_id))[0] == ({other} if unreadable else set())


async def test_two_names_of_one_device_count_once(world: Any) -> None:
    item = await _file(world, await _case(world, "lap-b", "LAP-B.corp.example"))
    assert _line(item["ask"]).startswith("Accepting covers 1 device: lap-b")


async def test_a_threat_with_no_device_is_named_with_no_device_count(world: Any) -> None:
    """Acceptance test 5."""
    case_id = await _case(world, keys=THREAT_KEYS, **THREAT)
    item = await _file(world, case_id)
    assert _line(item["ask"]) == "Accepting covers 1 threat: Emotet."
    await _answer(world, item["id"])
    [row] = (await _entry(world)).covers
    assert (row["subjects"], row["where"]) == ([["threat", "threat-1"]], ledger.NO_DEVICE)


async def test_a_threat_says_it_is_accepted_on_any_device_and_records_the_listed_ones(world: Any) -> None:
    case_id = await _case(world, "srv-a", keys=THREAT_KEYS, **THREAT)
    item = await _file(world, case_id)
    assert _line(item["ask"]).endswith("The threat is accepted on any other device too.")
    await _join(world, case_id, "lap-c", **THREAT)
    await _join(world, case_id, "lap-d", **{**THREAT, "subject_kind": "asset", "subject_ref": "lap-d"})
    await _answer(world, item["id"])
    entry = await _entry(world)
    assert {name for raw in entry.covers for name in raw.get("names", [])} == {"srv-a"}
    assert len((await _left(world, case_id))[0]) == 1, "the threat stays, the device that is its own subject leaves"


async def test_a_card_filed_before_covers_what_the_case_holds(world: Any) -> None:
    """Acceptance test 6."""
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id)
    async with world.sessions() as session:
        row = await session.get(WorkItem, uuid.UUID(item["id"]))
        row.payload = {k: v for k, v in row.payload.items() if k != ledger.OFFER_KEY}
        await session.commit()
    await _join(world, case_id, "lap-c")
    await _answer(world, item["id"])
    assert _pairs(await _entry(world)) == _on(A, "srv-a", "lap-c")
    assert await _left(world, case_id) == (set(), [])


async def test_a_rewritten_card_is_read_again_and_its_agent_writes_neither_line_nor_data(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id, _ask(context=f"{CONTEXT}\nAccepting covers 1 device: other-host."))
    assert _line(item["ask"]) == "Accepting covers 1 device: srv-a."
    await _join(world, case_id, "lap-c")
    kept = await _rewrite(world, item["id"], payload={"note": "kept", ledger.OFFER_KEY: {"items": []}})
    assert kept["payload"]["note"] == "kept"
    assert kept["payload"][ledger.OFFER_KEY] == item["payload"][ledger.OFFER_KEY]
    again = await _rewrite(world, item["id"], ask=_ask(context=item["ask"]["context"]))
    assert _line(again["ask"]) == "Accepting covers 2 devices: lap-c, srv-a."
    # The card read before lists one device: an answer to it is refused, never applied to two.
    assert again["ask"]["revision"] == 1
    with pytest.raises(Exception, match="changed since you read it"):
        await _answer(world, item["id"], ask_revision=0)
    await _answer(world, item["id"], ask_revision=1)
    assert _pairs(await _entry(world)) == _on(A, "srv-a", "lap-c")


async def test_a_card_that_no_longer_offers_to_accept_says_nothing(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id, REMEDIATION_ASK, "remediation")
    isolate = {"key": "C", "label": "Isolate the server"}
    again = await _rewrite(world, item["id"], ask={**REMEDIATION_ASK, "options": [PATCH, isolate]})
    assert "Accepting covers" not in again["ask"]["context"] and ledger.OFFER_KEY not in again["payload"]


async def test_a_second_card_on_an_accepted_case_lists_its_entry_and_keeps_it(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    await _answer(world, (await _file(world, case_id))["id"])
    await _join(world, case_id, "lap-c")
    item = await _file(world, case_id, _ask(question="Accept it again?"))
    line = _line(item["ask"])
    assert line.startswith("Accepting covers 1 device: srv-a.") and "accepted already" in line
    await _answer(world, item["id"])
    assert _pairs(await _entry(world)) == _on(A, "srv-a")


async def test_the_agent_applies_an_answer_with_what_its_card_listed(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id)
    await _join(world, case_id, "lap-c")
    async with world.sessions() as session:
        row = await session.get(WorkItem, uuid.UUID(item["id"]))
        offer = row.payload[ledger.OFFER_KEY]
        row.payload = {**row.payload, "answer": {"option": "A", "label": ACCEPT["label"]}}
        row.needs_human, row.status = None, "open"
        await session.flush()
        decision = (await session.execute(select(Decision))).scalar_one()
        decision.status, decision.answered_by, decision.answered_at = "answered", world.person, datetime.now(UTC)
        await session.flush()
        case = await session.get(CtemCase, case_id)
        reason, until, accepted = await answers.answered_acceptance(session, case, item["id"], now=datetime.now(UTC))
        assert accepted.offer == offer and "Accepting covers" not in reason
        await store.update_case(
            session, case, actor=str(world.person), actor_kind="agent", state="accepted_risk", reason=reason,
            owner_user_id=world.person, accepted_until=until, acceptance_answered=True, accepted=accepted,
        )  # fmt: skip
        await session.commit()
    assert _pairs(await _entry(world)) == _on(A, "srv-a")
    assert len((await _left(world, case_id))[0]) == 1


async def test_an_answer_applied_at_boot_keeps_to_its_card(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id)
    await _join(world, case_id, "lap-c")
    async with world.sessions() as session:
        row, case = await session.get(WorkItem, uuid.UUID(item["id"])), await session.get(CtemCase, case_id)
        at = datetime.now(UTC)
        row.payload = {**row.payload, "answer": {"option": "A", "answered_at": at.isoformat()}}
        gate = CtemCaseEvent(
            case_id=case_id, actor="system", kind="gate", from_value=answers.ACCEPT_RISK_GATE, to_value="answered",
            reason=str(world.person), evidence="A", at=at,
        )  # fmt: skip
        assert await answers._apply_missed_accept(session, case, [gate], now=at)
        await session.commit()
    assert _pairs(await _entry(world)) == _on(A, "srv-a")


async def test_a_free_text_accept_keeps_to_the_card(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id)
    await _join(world, case_id, "lap-c")
    await _answer(world, item["id"], "", text="I accept the risk, the server is isolated")
    entry = await _entry(world)
    assert _pairs(entry) == _on(A, "srv-a") and entry.reason == "I accept the risk, the server is isolated"


async def test_a_case_merged_in_before_the_answer_is_not_accepted(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id)
    other = await _case(world, "lap-c", cve=B, subject_ref=B, subject_label=B)
    async with world.sessions() as session:
        await store.merge_cases(
            session, organization_id=world.org, vertical="cyber", target_id=case_id, source_ids=[other], actor="agent"
        )
        await session.commit()
    await _answer(world, item["id"])
    entry = await _entry(world)
    assert _pairs(entry) == _on(A, "srv-a") and f"patch:vulnerability/{B.lower()}" not in entry.keys
    assert len((await _left(world, case_id))[0]) == 1


async def test_a_case_accepted_on_its_page_is_accepted_whole(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    await _file(world, case_id)
    await _join(world, case_id, "lap-c")
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        await store.update_case(
            session, case, actor=str(world.person), actor_kind="user", state="accepted_risk", reason="isolated",
            owner_user_id=world.person, accepted_until=datetime.now(UTC) + timedelta(days=30),
        )  # fmt: skip
        await session.commit()
    assert _pairs(await _entry(world)) == _on(A, "srv-a", "lap-c")


async def test_a_closed_signal_the_card_did_not_list_stays_as_history(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    item = await _file(world, case_id)
    await _join(world, case_id, "lap-c", is_open=False)
    await _answer(world, item["id"])
    assert _pairs(await _entry(world)) == _on(A, "srv-a")
    assert await _left(world, case_id) == (set(), [])
