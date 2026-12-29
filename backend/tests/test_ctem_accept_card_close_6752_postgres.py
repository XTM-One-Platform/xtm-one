# SPDX-License-Identifier: Apache-2.0

"""#6752 on PostgreSQL: a person who closes the case on the accept-risk card never accepts the risk.

The whole path, on each channel an answer comes from: the card is answered with a close, the case is not accepted,
a restart does not accept it either, and the agent closes it as not relevant with that same decision.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import decisions as decisions_api
from app.api.v1 import work_items as work_items_api
from app.models import decision_hooks
from app.models.chat import Conversation, Message
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.decision import Decision
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import decision_answer_links, decision_router, work_item_chat_answer
from app.services.builtin_tools import build_ctem_case_tools
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import relevance_record
from app.services.ctem.decisions import gate_answer as ctem_gate_answer
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import case_relevance
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_waiting_for_person_postgres import _row
from tests.test_work_item_workspace_scope_postgres import _make_agent, _make_user, _pointed_at_db

pytestmark = pytest.mark.integration

GATE = ctem_gate_answer.ACCEPT_RISK_GATE
ISSUE = SourceIssue(source="opencti", external_id="vuln--1", name="CVE-2026-1", cvss=9.8)
AFFECTED = {"score": 72, "bar": 50, "relevant": True}
ACCEPT = {"key": "accept", "label": "Accept the risk", "effect": "Accepts the risk for 90 days."}
#: A card filed since #6752 says which option accepts; its words say nothing.
UNTIL = (datetime.now(UTC) + timedelta(days=60)).date()
DATED = {"key": "A", "label": "Leave it as it is", "effect": "The case closes.", "accepted_until": UNTIL.isoformat()}
PATCH = {"key": "B", "label": "Patch now", "effect": "The patch is planned."}
BY_KEY = {"key": "close_not_relevant", "label": "Close as not relevant"}
BY_LABEL = {"key": "B", "label": "Close as not relevant now"}
CHANNELS = ["web_card", "inbox", "chat", "link"]


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The acting user sees the case's issue and may act on it."""
    seen = SimpleNamespace(org=None)

    async def _primary(_db: object) -> object:
        return SimpleNamespace(id=seen.org)

    async def _viewer(_db: object, _user_id: object, _vertical: object, **_kw: object) -> view_of.ViewerView:
        return view_of.ViewerView(issues={ISSUE.member_id: ISSUE}, open_ids={ISSUE.member_id})

    async def _acts(*_a: object, **_kw: object) -> bool:
        return True

    monkeypatch.setattr("app.services.organizations.get_primary", _primary)
    monkeypatch.setattr(view_of, "viewer_view", _viewer)
    monkeypatch.setattr(view_of, "acts_on_case", _acts)
    decision_hooks._HAS_TABLE.clear()
    yield seen
    decision_hooks._HAS_TABLE.clear()


async def _seed(sessions: Any, world: Any, close: dict[str, Any], accept: dict[str, Any] = ACCEPT) -> SimpleNamespace:
    """A case scoped proven affected, waiting on its accept-risk card, which also offers *close*."""
    now = datetime.now(UTC)
    async with sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title="Upgrade the portal",
            remediation_kind="upgrade",
            keys=["k"],
            pinned_issues=[],
            state="waiting_decision",
            state_since=now - timedelta(hours=2),
        )
        session.add(case)
        await session.flush()
        session.add(CtemCaseIssue(case_id=case.id, source=ISSUE.source, external_id=ISSUE.external_id, open=True))
        person = await _make_user(session, email="person@example.com")
        agent = await _make_agent(session)
        item = _row(
            person,
            title="Accept the risk?",
            owner_agent_id=agent.id,
            status="blocked",
            needs_human=True,
            blocked_reason="accept?",
            ask={"question": "Accept the risk?", "options": [accept, close], "recommendation": accept["key"]},
            description="brief",
            correlation_key=f"ctem:accept-risk:{case.id}",
            payload={},
        )
        session.add(item)
        await session.flush()
        for kind, values in (
            ("note", {"reason": "Verdict scoping: proven affected."}),
            (case_relevance.RELEVANCE_KIND, {"evidence": json.dumps(relevance_record.relevance_record(AFFECTED))}),
            ("gate", {"from_value": GATE, "to_value": "waited", "work_item_id": str(item.id)}),
        ):
            session.add(CtemCaseEvent(case_id=case.id, actor="agent", kind=kind, at=now - timedelta(hours=2), **values))
        conversation = Conversation(id=uuid.uuid4(), user_id=person.id, agent_id=agent.id, channel="web")
        session.add(conversation)
        await session.flush()
        session.add(Message(conversation_id=conversation.id, role="user", content="go with that one", sequence=1))
        await session.commit()
        world.org = org.id
        return SimpleNamespace(
            case=case.id, item=item.id, person=person.id, agent=agent.id, conversation=conversation.id
        )


async def _answer(sessions: Any, ids: SimpleNamespace, channel: str, option: str) -> None:
    """The person's answer, through the entry point of *channel*."""
    if channel == "chat":
        await work_item_chat_answer.answer_in_conversation(
            work_item_id=str(ids.item),
            agent_id=str(ids.agent),
            user_id=str(ids.person),
            conversation_id=str(ids.conversation),
            quote="go with that one",
            option=option,
        )
        return
    async with sessions() as session:
        person = await session.get(User, ids.person)
        if channel == "web_card":
            await work_items_api.answer_work_item(
                str(ids.item), work_items_api.WorkItemAnswer(option=option), user=person
            )
        elif channel == "inbox":
            await decision_router.answer_decision(session, f"work_item:{ids.item}", person, option=option)
        else:
            decision = await session.scalar(select(Decision).where(Decision.source_id == ids.item))
            expires = decision_answer_links.expiry_for(None)
            token = decision_answer_links.mint_token(decision.id, option, ids.person, "email", expires)
            await decisions_api.answer_by_link(
                token, decisions_api.LinkAnswer(), user=person, db=session, _agentic_gate=None
            )
        await session.commit()


async def _close(ids: SimpleNamespace, **kw: Any) -> str:
    """The agent's close as not relevant, as its tool writes it."""
    _defs, executor = build_ctem_case_tools(user_id=str(ids.person), agent_id=str(ids.agent))
    args = {
        "case_id": str(ids.case),
        "state": "resolved",
        "resolution_kind": "not_relevant",
        "evidence": "Not relevant: the device record is retired.",
        **kw,
    }
    result = await executor.execute_tool(ToolCall(id=uuid.uuid4().hex, name="update_ctem_case", arguments=args))
    return str(result.content)


async def _read(sessions: Any, ids: SimpleNamespace) -> tuple[CtemCase, list[CtemCaseEvent]]:
    async with sessions() as session:
        case = await session.get(CtemCase, ids.case)
        assert case is not None
        rows = await session.scalars(select(CtemCaseEvent).where(CtemCaseEvent.case_id == ids.case))
        return case, list(rows)


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("close", [BY_KEY, BY_LABEL], ids=["by_key", "by_label"])
async def test_a_close_on_the_accept_card_closes_and_never_accepts(
    world: Any, channel: str, close: dict[str, Any]
) -> None:
    async with scratch_database("ctemacceptclose", tables=ALL_TABLES, extensions=("vector",)) as db:
        ids = await _seed(db.sessions, world, close)
        async with _pointed_at_db(db.sessions):
            assert '"updated"' not in await _close(ids), "an agent alone does not close a proven exposure"
            await _answer(db.sessions, ids, channel, close["key"])

            case, events = await _read(db.sessions, ids)
            assert (case.state, case.accepted_reason, case.accepted_until) == ("waiting_decision", None, None)
            gates = [(e.to_value, e.evidence) for e in events if e.kind == "gate" and e.to_value != "waited"]
            assert gates == [("answered", close["key"])], "the wait is paired with what the person chose"

            # A restart: the boot repair reads the same answer and accepts nothing.
            async with db.sessions() as session:
                counts = await ctem_gate_answer.repair(session)
                await session.commit()
            assert counts["missed_accepts_applied"] == 0
            case, _ = await _read(db.sessions, ids)
            assert case.state != "accepted_risk" and case.accepted_until is None

            said = await _close(ids, decision_item_id=str(ids.item))
            assert '"updated"' in said, said
            case, events = await _read(db.sessions, ids)
            assert (case.state, case.resolution_kind) == ("resolved", "not_relevant")
            assert case.accepted_reason is None and case.accepted_until is None
            assert "accepted_risk" not in {e.to_value for e in events if e.kind == "state"}
            closed = [e for e in events if e.kind == "state" and e.to_value == "resolved"]
            assert len(closed) == 1 and str(ids.item) in str(closed[0].evidence)
        async with db.sessions() as session:
            assert await session.scalar(select(func.count(WorkItem.id))) == 1, "no second card"


@pytest.mark.parametrize("channel", CHANNELS)
async def test_the_accept_of_the_same_card_still_accepts(world: Any, channel: str) -> None:
    async with scratch_database("ctemacceptclose", tables=ALL_TABLES, extensions=("vector",)) as db:
        ids = await _seed(db.sessions, world, BY_KEY)
        async with _pointed_at_db(db.sessions):
            await _answer(db.sessions, ids, channel, "accept")
            case, _ = await _read(db.sessions, ids)
            assert case.state == "accepted_risk" and case.accepted_reason and case.accepted_until is not None


@pytest.mark.parametrize("channel", CHANNELS)
async def test_the_option_that_carries_its_end_date_is_the_accept(world: Any, channel: str) -> None:
    async with scratch_database("ctemacceptclose", tables=ALL_TABLES, extensions=("vector",)) as db:
        ids = await _seed(db.sessions, world, PATCH, DATED)
        async with _pointed_at_db(db.sessions):
            await _answer(db.sessions, ids, channel, DATED["key"])
            case, _ = await _read(db.sessions, ids)
            assert case.state == "accepted_risk" and case.accepted_until is not None
            assert case.accepted_until.astimezone(UTC).date() == UNTIL


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("accept", [ACCEPT, DATED], ids=["filed_before", "dated"])
async def test_an_option_that_is_not_the_accept_is_left_to_the_run(
    world: Any, channel: str, accept: dict[str, Any]
) -> None:
    async with scratch_database("ctemacceptclose", tables=ALL_TABLES, extensions=("vector",)) as db:
        ids = await _seed(db.sessions, world, PATCH, accept)
        async with _pointed_at_db(db.sessions):
            await _answer(db.sessions, ids, channel, PATCH["key"])
            async with db.sessions() as session:
                item = await session.get(WorkItem, ids.item)
                assert item is not None and item.status == "open", "the Gate answered run takes the answer"
                counts = await ctem_gate_answer.repair(session)
                await session.commit()
            assert counts["missed_accepts_applied"] == 0
            case, events = await _read(db.sessions, ids)
            assert case.state != "accepted_risk" and case.accepted_until is None and case.accepted_reason is None
            gates = [(e.to_value, e.evidence) for e in events if e.kind == "gate" and e.to_value != "waited"]
            assert gates == [("answered", PATCH["key"])]
            _defs, executor = build_ctem_case_tools(user_id=str(ids.person), agent_id=str(ids.agent))
            args = {"case_id": str(ids.case), "state": "accepted_risk", "decision_item_id": str(ids.item)}
            call = ToolCall(id=uuid.uuid4().hex, name="update_ctem_case", arguments=args)
            assert "was not answered with an accept" in str((await executor.execute_tool(call)).content)
