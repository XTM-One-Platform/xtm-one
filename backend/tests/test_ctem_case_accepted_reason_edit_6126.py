# SPDX-License-Identifier: Apache-2.0

"""#6126: a reason sent without a state is never dropped; an accepted case's reason has an audited edit.

Before, ``update_case`` read ``reason`` only with a state change, so ``update_ctem_case(reason=...)`` with no
state answered success while writing nothing, and the answer listed ``reason`` neither in ``changed`` nor in
``unchanged``. Now a reason alone edits the reason of a case in ``accepted_risk`` (one ``accepted_reason``
event, the previous words kept in its evidence, state, ``state_since`` and ``accepted_until`` unchanged, no
loop event queued), or is refused on any other state; the agent tool names the person whose words they are.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import case_audit_view as audit_view
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping.pending_events import PendingEvents

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
PERSON = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
AGENT = "agent:ctem-loop"
DRAFTED = "Accept the risk (drafted on the decision card)"
WORDS = "It is just a framework, we accept."


class _Session:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _accepted() -> CtemCase:
    case = CtemCase(id=uuid.uuid4(), title="Exposure of a developer tool", state="accepted_risk")
    case.state_since = NOW - timedelta(days=5)
    case.accepted_reason = DRAFTED
    case.accepted_until = NOW + timedelta(days=40)
    case.owner_user_id = uuid.UUID(PERSON)
    return case


def _events(db: _Session) -> list[CtemCaseEvent]:
    return [r for r in db.added if isinstance(r, CtemCaseEvent)]


@pytest.mark.asyncio
async def test_a_persons_reason_alone_edits_an_accepted_case_with_one_audited_event() -> None:
    case = _accepted()
    since, until = case.state_since, case.accepted_until
    db, pending = _Session(), PendingEvents()
    await store.update_case(
        cast(AsyncSession, db), case, actor=PERSON, actor_kind="user", reason=WORDS, now=NOW, events=pending
    )
    assert case.accepted_reason == WORDS
    assert case.state == "accepted_risk" and case.state_since == since and case.accepted_until == until
    events = _events(db)
    assert [(e.kind, e.actor, e.reason) for e in events] == [(close_reasons.ACCEPTED_REASON_KIND, PERSON, WORDS)]
    # Structured, rendered through the catalog: never a stored English sentence (UX round 1 on #6132, B2).
    assert json.loads(events[0].evidence or "") == {"previous": DRAFTED, "relayed_by": None}
    assert events[0].at == NOW
    # No reopen, no loop re-run, no owner change: nothing is queued for the loop.
    assert not pending.items


@pytest.mark.asyncio
async def test_the_relaying_agent_is_named_and_the_same_words_write_nothing() -> None:
    case = _accepted()
    db = _Session()
    assert store.edit_accepted_reason(cast(AsyncSession, db), case, WORDS, person=PERSON, relayed_by=AGENT, now=NOW)
    (event,) = _events(db)
    assert event.actor == PERSON and json.loads(event.evidence or "") == {"previous": DRAFTED, "relayed_by": AGENT}
    assert audit_view.relayed_by({"kind": event.kind, "evidence": event.evidence}) == AGENT
    assert audit_view.relayed_by({"kind": "note", "evidence": event.evidence}) is None
    assert not store.edit_accepted_reason(cast(AsyncSession, db), case, f"  {WORDS} ", person=PERSON, now=NOW)
    assert len(_events(db)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["new", "analyzing", "remediating", "resolved", "mitigated_watching"])
async def test_a_reason_alone_on_any_other_state_is_refused_never_dropped(state: str) -> None:
    case = CtemCase(id=uuid.uuid4(), title="t", state=state, state_since=NOW)
    db = _Session()
    with pytest.raises(rules.CaseRuleError, match=f"this case is {state}"):
        await store.update_case(cast(AsyncSession, db), case, actor=PERSON, actor_kind="user", reason=WORDS, now=NOW)
    assert not db.added and case.state == state


@pytest.mark.asyncio
async def test_an_agent_reason_alone_through_the_store_is_refused() -> None:
    case = _accepted()
    db = _Session()
    with pytest.raises(rules.CaseRuleError, match="reason_by"):
        await store.update_case(cast(AsyncSession, db), case, actor=AGENT, actor_kind="agent", reason=WORDS, now=NOW)
    assert case.accepted_reason == DRAFTED and not db.added


def test_an_empty_reason_is_refused() -> None:
    with pytest.raises(rules.CaseRuleError, match="cannot be empty"):
        store.edit_accepted_reason(cast(AsyncSession, _Session()), _accepted(), "   ", person=PERSON, now=NOW)


@pytest.mark.asyncio
async def test_a_state_change_with_its_reason_is_unchanged() -> None:
    case = CtemCase(id=uuid.uuid4(), title="t", state="accepted_risk", state_since=NOW)
    db = _Session()
    await store.update_case(
        cast(AsyncSession, db), case, actor=PERSON, actor_kind="user", state="new", reason="re-scoped", now=NOW
    )
    assert [(e.kind, e.reason) for e in _events(db)] == [("state", "re-scoped")]


def test_the_accepted_to_accepted_refusal_stays() -> None:
    # #5966, #6001: re-sending accepted_risk without an answered accept is still refused.
    with pytest.raises(rules.CaseRuleError, match="already accepted_risk"):
        rules.check_transition(
            current="accepted_risk",
            target="accepted_risk",
            actor_kind="user",
            owner_user_id=PERSON,
            reason=WORDS,
            accepted_until=NOW + timedelta(days=30),
            now=NOW,
        )


def test_the_edit_is_on_the_audit_trail_as_a_change() -> None:
    assert close_reasons.ACCEPTED_REASON_KIND in audit.CARRY_KINDS
    assert close_reasons.ACCEPTED_REASON_KIND in audit.CHANGE_KINDS
    assert len(close_reasons.ACCEPTED_REASON_KIND) <= 20  # ctem_case_events.kind is String(20)
