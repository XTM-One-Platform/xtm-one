"""A demo copy reset to a gate carries the source's decision as it was asked (#3528)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models import decision_hooks
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_demo as demo
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
SOURCE = "11111111-1111-4111-8111-111111111111"
COPY = "22222222-2222-4222-8222-222222222222"


def _asked(case_id: str) -> dict[str, Any]:
    return {
        "question": "Mobilize the Edge and Chrome patch for CVE-2026-1?",
        "context": f"Exposure briefing of case {case_id}: 12 hosts run the vulnerable build.",
        "context_full": f"Full evidence of case {case_id}.",
        "options": [
            {"key": "A", "label": "Mobilize", "effect": "Open the remediation ticket and notify the owners."},
            {"key": "B", "label": "Keep open", "effect": "Back to analysis: more evidence first."},
            {"key": "C", "label": "Accept the risk", "effect": "Close with an accepted risk for 30 days."},
        ],
        "recommendation": "A",
        "deadline": "2026-12-01T10:00:00Z",
        "recipient_groups": ["33333333-3333-4333-8333-333333333333"],
        "links": [
            {"label": "Open the case", "url": f"https://ctem.one/ctem/cases/{case_id}", "kind": "ctem_case"},
            {"label": "NVD", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-1"},
        ],
    }


# -- pure ------------------------------------------------------------------------------------------


def test_the_copied_ask_keeps_the_decision_and_names_the_copy() -> None:
    ask = demo.copied_ask(_asked(SOURCE), SOURCE, COPY)
    assert ask is not None
    assert ask["question"] == _asked(SOURCE)["question"]
    assert [o["effect"] for o in ask["options"]] == [o["effect"] for o in _asked(SOURCE)["options"]]
    assert ask["recommendation"] == "A"
    # Every mention of the source is re-pointed at the copy: links and texts.
    assert ask["links"][0]["url"] == f"https://ctem.one/ctem/cases/{COPY}"
    assert ask["links"][1]["url"] == "https://nvd.nist.gov/vuln/detail/CVE-2026-1"
    assert COPY in ask["context"] and COPY in ask["context_full"]
    assert SOURCE not in repr(ask)
    # The source's deadline and group addressing are not the copy's.
    assert "deadline" not in ask and "recipient_groups" not in ask


def test_the_brief_drops_the_stamped_notes_on_top_only() -> None:
    brief = "Brief line.\n\n2026-12-01 10:00Z: quoted later, kept"
    noted = f"2026-12-03 09:02Z (run abc): ANSWERED by sam: [A] Mobilize\n\n2026-12-03 09:01Z: note\n\n{brief}"
    assert demo.brief_of(noted) == brief
    assert demo.brief_of(brief) == brief
    assert demo.brief_of("2026-12-03 09:02Z: ANSWERED: [A]") is None
    assert demo.brief_of(None) is None


def test_a_reset_copy_card_takes_the_production_answer_and_a_plain_copy_keeps_the_record() -> None:
    copy = CtemCase(demo=True, demo_live=False)
    reset = {demo.RESET_PAYLOAD_KEY: {"gate": "ctem.mobilize", "state": "remediating", "resolution_kind": None}}
    assert demo.takes_production_answer(copy, reset) is True
    assert demo.takes_production_answer(copy, {"case_id": COPY}) is False
    assert demo.takes_production_answer(copy, None) is False
    # A copy gone live answers every later gate as in production.
    demo.go_live(copy)
    assert copy.demo_live is True and demo.takes_production_answer(copy, None) is True


def test_a_live_demo_frame_is_marked_for_administrators_alone() -> None:
    from app.services.ctem.core.loop_stream import ADMINS_ONLY
    from app.services.ctem.scoping.pending_events import PendingEvents

    pending = PendingEvents()
    live = CtemCase(id=uuid.UUID(COPY), demo=True, demo_live=True, state="remediating")
    prod = CtemCase(id=uuid.UUID(SOURCE), demo=False, demo_live=False, state="remediating")
    staged = CtemCase(id=uuid.uuid4(), demo=True, demo_live=False, state="remediating")
    for case in (live, prod, staged):
        pending.frame(case, "state", NOW)
    assert [f.get(ADMINS_ONLY) for f in pending.frames] == ["1", None]


def test_an_ask_without_options_is_not_copied() -> None:
    assert demo.copied_ask(None, SOURCE, COPY) is None
    assert demo.copied_ask({"question": "Why?"}, SOURCE, COPY) is None


def test_repoint_rewrites_nested_payloads_without_sharing_them() -> None:
    payload = {"case_id": SOURCE, "refs": [{"case": SOURCE}, 3], SOURCE: True, "n": None}
    moved = demo.repoint(payload, SOURCE, COPY)
    assert moved == {"case_id": COPY, "refs": [{"case": COPY}, 3], COPY: True, "n": None}
    assert payload["case_id"] == SOURCE and payload["refs"][0]["case"] == SOURCE


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    # The decision hook caches whether its table exists per database: a scratch one starts unread.
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("ctemdemocard", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: AsyncSession) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    admin = User(
        id=uuid.uuid4(), email=f"a-{uuid.uuid4().hex[:8]}@test.local", full_name="A", hashed_password="x", role="admin"
    )
    recipient = User(id=uuid.uuid4(), email=f"r-{uuid.uuid4().hex[:8]}@test.local", full_name="R", hashed_password="x")
    session.add_all([org, admin, recipient])
    await session.flush()
    case = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Patch Edge and Chrome",
        remediation_kind="upgrade",
        keys=["upgrade:google/chrome@120"],
        pinned_issues=[],
        state="remediating",
        state_since=NOW + timedelta(minutes=3),
    )
    session.add(case)
    await session.flush()
    session.add_all(
        [
            CtemCaseEvent(case_id=case.id, at=NOW, actor="system", kind="created", to_value="k"),
            CtemCaseEvent(
                case_id=case.id,
                at=NOW + timedelta(minutes=1),
                actor="system",
                kind="gate",
                from_value="ctem.mobilize",
                to_value="waited",
            ),
            CtemCaseEvent(
                case_id=case.id,
                at=NOW + timedelta(minutes=2),
                actor="sam",
                kind="gate",
                from_value="ctem.mobilize",
                to_value="answered",
                evidence="A",
            ),
        ]
    )
    # The source card as the fleet files it: waiting for a person, then answered,
    # which clears its ask (#762); its decision row keeps the ask it was asked with.
    card = WorkItem(
        id=uuid.uuid4(),
        user_id=admin.id,
        title=f"Mobilize case {case.id}",
        payload={"case_id": str(case.id), "ctem_case_id": str(case.id)},
        status="blocked",
        priority="high",
        correlation_key=f"ctem:f1:case-mobilize:{case.id}",
        needs_human=True,
        blocked_reason=f"Mobilize gate of case {case.id}: owners resolved from the asset inventory.",
        description=f"Brief of case {case.id}.",
        waits_for_user_id=recipient.id,
        waits_for_group_ids=["33333333-3333-4333-8333-333333333333"],
        ask=_asked(str(case.id)),
        source="agent",
    )
    session.add(card)
    await session.flush()
    card.needs_human = None
    card.ask = None
    card.status = "done"
    # The answer prepends its stamped note to the brief (work_item.answer_work_item).
    card.description = f"2026-12-03 09:02Z (run abc): ANSWERED by sam: [A] Mobilize\n\n{card.description}"
    card.payload = {**(card.payload or {}), "answer": {"option": "A", "label": "Mobilize"}}
    await session.commit()
    return {"admin": admin, "admin_id": admin.id, "case": case.id}


async def _card(session: AsyncSession, case_id: uuid.UUID) -> WorkItem:
    return (
        await session.execute(select(WorkItem).where(WorkItem.correlation_key.like(f"ctem:%{case_id}")))
    ).scalar_one()


@pytest.mark.integration
async def test_a_reset_copy_shows_the_source_decision_as_it_was_asked_re_pointed_at_the_copy() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        source_id = world["case"]
        source = await session.get(CtemCase, source_id)
        assert source is not None
        assert (await _card(session, source_id)).ask is None
        clone = await demo.clone_case(
            session,
            source,
            actor="admin",
            now=NOW + timedelta(hours=1),
            reset_to_gate="mobilize",
            user_id=world["admin"].id,
        )
        clone_id = clone.id
        await session.commit()
        session.expire_all()
        card = await _card(session, clone_id)
        ask = card.ask or {}
        expected = demo.copied_ask(_asked(str(source_id)), str(source_id), str(clone_id))
        assert expected is not None
        # The decision content of the source card, never the Approve / Reject placeholder.
        assert ask["question"] == expected["question"]
        assert ask["options"] == expected["options"] and ask["recommendation"] == "A"
        assert ask["context"] == expected["context"] and ask["context_full"] == expected["context_full"]
        # The case link is the platform's own (``with_case_link``), re-pointed at the copy; the sources follow.
        assert ask["links"][0]["url"].endswith(f"/ctem/cases/{clone_id}")
        assert ask["links"][1:] == expected["links"][1:]
        # Re-pointed at the copy: the ask, the payload, the title and the technical details.
        assert str(source_id) not in repr(ask)
        payload = card.payload or {}
        assert payload["case_id"] == str(clone_id) and payload["ctem_case_id"] == str(clone_id)
        assert "answer" not in payload and payload[demo.RESET_PAYLOAD_KEY]["state"] == "remediating"
        assert card.title == f"Mobilize case {clone_id}"
        assert card.blocked_reason == f"Mobilize gate of case {clone_id}: owners resolved from the asset inventory."
        assert card.status == "blocked" and card.needs_human is True
        # The copy waits for the administrator who cloned it, never the source's recipients,
        # and carries the brief without the source's answer note.
        assert card.waits_for_user_id == world["admin_id"] and card.waits_for_group_ids is None
        assert card.description == f"Brief of case {clone_id}."
        # The copy's card opens its own decision row with that ask: the case page reads the card by it.
        from app.models.decision import Decision

        row = (
            await session.execute(
                select(Decision).where(Decision.source_type == "work_item", Decision.source_id == card.id)
            )
        ).scalar_one()
        assert row.status == "open" and row.ask["question"] == expected["question"]
        assert [o["key"] for o in row.ask["options"]] == ["A", "B", "C"]
        # Nothing on the card reads as a demo.
        assert "demo" not in f"{card.title} {ask}".lower()
        # The source card keeps its own ids.
        source_card = await _card(session, source_id)
        assert source_card.payload["case_id"] == str(source_id) and source_card.status == "done"


@pytest.mark.integration
async def test_an_answered_reset_copy_is_worked_as_in_production_and_the_source_is_untouched() -> None:
    from app.services.ctem.cases import case_run_start as run_start
    from app.services.ctem.cases import openaev_events as aev

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        source_id = world["case"]
        source = await session.get(CtemCase, source_id)
        assert source is not None
        clone = await demo.clone_case(
            session,
            source,
            actor="admin",
            now=NOW + timedelta(hours=1),
            reset_to_gate="mobilize",
            user_id=world["admin"].id,
        )
        clone_id = clone.id
        clone.validations = [{"provider": "openaev", "ref": "simulation/aev-1"}]
        await session.commit()
        # Before its answer the copy stays outside the loop (#3475).
        assert (await run_start.case_start(session, clone_id)).error == run_start.CASE_DEMO
        card = await _card(session, clone_id)
        copy = await session.get(CtemCase, clone_id)
        assert copy is not None and demo.takes_production_answer(copy, card.payload)
        demo.go_live(copy)
        await session.commit()
        session.expire_all()
        # Gone live: its runs start, its events are kept and its OpenAEV results come back to it.
        assert (await run_start.case_start(session, clone_id)).proceed is True
        kept = await run_start.events_start(session, [{"object_type": "ctem_case", "object_id": str(clone_id)}])
        assert kept.changed is False and len(kept.events) == 1
        assert clone_id in {c.id for c in await aev.matching_cases(session, "aev-1")}
        # The by-ref finder matches it too; a staged copy is never matched (review of #3535).
        from app.services.ctem.cases import cases_store as store

        org_id = (await session.get(CtemCase, clone_id)).organization_id  # type: ignore[union-attr]
        found = await store.case_ids_for_validation_ref(
            session, organization_id=org_id, provider="openaev", ref="simulation/aev-1"
        )
        assert clone_id in found
        # A ref the source names too is the source's simulation: the production case alone answers it.
        reread_source = await session.get(CtemCase, source_id)
        assert reread_source is not None
        reread_source.validations = [{"provider": "openaev", "ref": "simulation/aev-1"}]
        await session.commit()
        both = await store.case_ids_for_validation_ref(
            session, organization_id=org_id, provider="openaev", ref="simulation/aev-1"
        )
        assert both == [source_id]
        reread_source.validations = []
        await session.commit()
        # Its platform events reach administrators alone, as its page does.
        from app.services.ctem.reporting.cases_view import user_sees_case

        recipient = (await session.execute(select(User).where(User.role != "admin"))).scalars().first()
        assert recipient is not None
        assert await user_sees_case(session, recipient.id, clone_id) is False
        # Still never counted with the organisation's cases, and the source is not written.
        reread = await session.get(CtemCase, source_id)
        assert reread is not None and reread.demo_live is False and reread.state == "remediating"
