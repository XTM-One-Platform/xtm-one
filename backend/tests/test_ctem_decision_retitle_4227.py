"""A first-measurement case retitled carries its new count onto its open decisions (#4227).

The remediation decision copied the case title once, at filing ("Remediation
decision: Measure 2 assets of ..."); the roll-up kept its own title current as
assets joined or were measured, so the card a person approved understated the
case (499 assets on the case, 370 on its card). The retitle now rewrites the
open decision's title and ask in place, and the group card line of a grouped
member; an answered or finished decision keeps what it asked.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_open, decision_group_cards, decision_titles, member_close
from app.services.ctem.scoping import pending_events, stale_decisions
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
OLD = "Measure 2 assets of Data theft for the first time (no test evidence yet)"
NEW = "Measure 5 assets of Data theft for the first time (no test evidence yet)"


def _ask(title: str) -> dict[str, Any]:
    return {
        "question": f"Which remediation do we apply to the case {title}?",
        "context": "P3 case. The remediation decision waits because the loss is above the threshold.",
        "options": [
            {"key": "A", "label": "Measure now", "effect": "Run the first measurement."},
            {"key": "B", "label": "Accept", "effect": "Accept the risk."},
        ],
        "recommendation": "A",
    }


# --- Pure ---------------------------------------------------------------------


def test_the_ask_names_the_new_title_and_keeps_its_choice() -> None:
    ask = _ask(OLD)
    out = decision_titles.retitled_ask(ask, OLD, NEW)
    assert out is not None and out is not ask
    assert out["question"] == f"Which remediation do we apply to the case {NEW}?"
    assert (out["options"], out["recommendation"], out["context"]) == (ask["options"], "A", ask["context"])
    assert ask["question"].endswith(f"{OLD}?")  # the stored ask is never mutated in place


def test_nothing_changes_when_the_title_is_not_named_or_unchanged() -> None:
    assert decision_titles.retitled_ask(_ask("another case"), OLD, NEW) is None
    assert decision_titles.retitled_ask(_ask(OLD), OLD, OLD) is None
    assert decision_titles.retitled_ask(None, OLD, NEW) is None
    assert decision_titles.retitled_text(f"Remediation decision: {OLD}", OLD, NEW) == f"Remediation decision: {NEW}"
    assert decision_titles.retitled_text("Remediation decision: x", "", NEW) is None


def test_only_the_gates_of_the_case_are_its_decisions() -> None:
    case_id = str(uuid.uuid4())
    assert decision_titles.is_case_decision_key(f"ctem:remediation:{case_id}", case_id)
    assert decision_titles.is_case_decision_key(f"ctem:detection-gap:{case_id}", case_id)
    assert not decision_titles.is_case_decision_key(f"ctem:remediation:{uuid.uuid4()}", case_id)
    assert not decision_titles.is_case_decision_key(f"dev:remediation:{case_id}", case_id)
    assert not decision_titles.is_case_decision_key(f"ctem:group:first_measure:user-{case_id}", case_id)


# --- On PostgreSQL ---------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemretitle4227", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """No owner lookup, no inventory read, no opening budget: the retitle is under test."""
    from app.services.ctem.cases import case_owner as ctem_case_owner
    from app.services.ctem.cases import opening_budget
    from app.services.ctem.scoping import opening_pause

    async def no_owner(_db: Any, _signal: Any, _case: Any = None) -> ctem_case_owner.Route:
        return ctem_case_owner.Route()

    async def yes(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(ctem_case_owner, "route_for_signal", no_owner)
    monkeypatch.setattr(opening_pause, "is_on", yes)
    monkeypatch.setattr(opening_budget, "take_opening_token", yes)


def _signal(asset_id: str, org_id: uuid.UUID) -> CtemSignal:
    return CtemSignal(
        id=uuid.uuid4(),
        organization_id=org_id,
        trigger_path="control_decay",
        lens="inside",
        source_provider="opencrq",
        subject_kind="asset",
        subject_ref=f"host-{asset_id}",
        subject_label=f"host-{asset_id}: reported by a connector but never measured",
        dedupe_key=f"control_decay:opencrq:asset:{asset_id}:never_measured:never",
        evidence={"state": "never_measured", "opencrq_asset_ids": [asset_id], "risk_scenario": "Data theft"},
        state="confirmed",
        decision={
            "outcome": "case",
            "state": "confirmed",
            "severity": "P3",
            "sla_hours": 720,
            "scope": {"risk_scenarios": [{"id": "rs", "name": "Data theft"}], "sources": []},
        },
        recorded_via="listener",
        recorded_by="system",
    )


async def _open(session: AsyncSession, org_id: uuid.UUID, assets: list[str]) -> None:
    signals = [_signal(a, org_id) for a in assets]
    session.add_all(signals)
    await session.flush()
    for signal in signals:
        await case_open.open_from_signal(session, signal, events=pending_events.PendingEvents(), now=NOW)
    await session.flush()


def _decision(case: CtemCase, key: str, **extra: Any) -> WorkItem:
    return WorkItem(
        id=uuid.uuid4(),
        title=f"Remediation decision: {case.title}",
        correlation_key=f"{key}{case.id}",
        status="blocked",
        priority="high",
        needs_human=True,
        ask=_ask(case.title),
        payload={"ctem_case_id": str(case.id)},
        source="agent",
        last_activity_at=NOW,
        **extra,
    )


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_joins_and_measurements_carry_the_count_onto_the_open_decision() -> None:
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        await _open(session, org.id, ["a0", "a1"])
        (case,) = (
            await session.execute(
                select(CtemCase).where(CtemCase.organization_id == org.id, CtemCase.state.in_(OPEN_STATES))
            )
        ).scalars()
        assert case.title == OLD
        live = _decision(case, "ctem:remediation:")
        answered = _decision(case, "ctem:validation:")
        answered.needs_human = False
        answered.payload = {"answer": {"answered_at": NOW.isoformat(), "option": "A"}}
        done = _decision(case, "ctem:review:")
        done.status, done.needs_human = "done", False
        session.add_all([live, answered, done])
        await session.flush()
        live_id, options = live.id, list(live.ask["options"])

        # Step 2: three more assets join, the case and its open decision say 5.
        await _open(session, org.id, ["a2", "a3", "a4"])
        assert case.title == NEW
        assert live.id == live_id
        assert live.title == f"Remediation decision: {NEW}"
        assert live.ask["question"].endswith(f"{NEW}?")
        assert (live.ask["options"], live.ask["recommendation"]) == (options, "A")
        # An answered or finished decision keeps what it asked.
        assert answered.title == done.title == f"Remediation decision: {OLD}"

        # Step 3: one asset measured, both say 4.
        await member_close.close_first_measured(session, organization_id=org.id, measured_asset_ids={"a0"}, now=NOW)
        four = "Measure 4 assets of Data theft for the first time (no test evidence yet)"
        assert case.title == four
        assert live.title == f"Remediation decision: {four}" and four in live.ask["question"]


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_grouped_member_shows_the_new_count_on_its_group_card() -> None:
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        await _open(session, org.id, ["a0", "a1"])
        (case,) = (await session.execute(select(CtemCase).where(CtemCase.organization_id == org.id))).scalars()
        group = WorkItem(
            id=uuid.uuid4(),
            title="",
            correlation_key="ctem:group:first_measure:user-x",
            status="blocked",
            priority="high",
            needs_human=True,
            payload={},
            source="agent",
            last_activity_at=NOW,
        )
        session.add(group)
        await session.flush()
        member = _decision(case, "ctem:validation:")
        member.needs_human = None
        member.blocked_reason = f"{stale_decisions.GROUPED_REASON_LEAD}{group.id}"
        member.blocked_on = [str(group.id)]
        session.add(member)
        await session.flush()
        line = {"item_id": str(member.id), "case_id": str(case.id), "title": member.title, "recommended": "A"}
        decision_group_cards.write_group(
            group, decision_group_cards.FIRST_MEASURE, "user-x", [line], NOW, option_keys=["A", "B"]
        )
        await session.flush()
        assert OLD in group.ask["context"]

        await _open(session, org.id, ["a2", "a3", "a4"])
        assert member.title == f"Remediation decision: {NEW}"
        assert group.payload["group"]["members"][0]["title"] == member.title
        assert NEW in group.ask["context"] and OLD not in group.ask["context"]
