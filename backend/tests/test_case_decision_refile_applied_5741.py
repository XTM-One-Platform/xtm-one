"""A re-filed folded change never re-asks what the case applied, keeps its ask, settles once per case and key (#5741).

#5611 re-filed every folded drafted change a technique-less decision did not name: a rule the case had
already deployed for the same technique was asked again, as a bare Apply / Decline card, and a re-filed
card could fold into the next decision of the case and be re-filed again when that one ended.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models import decision_hooks
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import work_item as wi
from app.services import work_item_case_decision_fold as fold
from app.services.company_managed_writes import person_writer
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_case_tools import env  # noqa: F401 (env: fixture)
from tests.test_detection_desk_no_response_production_change_5530 import (  # noqa: F401 (desk_env: fixture)
    SIM_X,
    _gate_env,
    _propose,
    desk_env,
)
from tests.work_item_owner import add_owner, owner_of

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
WRITER = person_writer(is_admin=False)
ACCEPT_EFFECT = "The gap stays open as a residual risk the case owner accepts until its end date."


def _gap_key(asset: uuid.UUID, technique: str, cause: str) -> str:
    return f"openaev:detection-desk:gap:{asset}:{technique}:{cause}"


# -- pure ------------------------------------------------------------------------------------------


def test_an_applied_change_covers_the_same_technique_and_cause() -> None:
    applied = [fold.Applied("T1059.001", "no_rule", "detection gap k answered done")]
    entry = {"key": "k", "technique": "t1059.001 PowerShell", "root_cause": "no_rule", "rule_draft": "x"}
    assert fold.applied_cover(entry, applied) == applied[0]
    assert fold.applied_cover({**entry, "root_cause": ""}, applied) == applied[0]
    assert fold.applied_cover({**entry, "root_cause": "no_response"}, applied) is None
    assert fold.applied_cover({**entry, "technique": "T1547.001"}, applied) is None
    # A briefing drafts no change: never "covered by an apply", it is simply kept.
    assert fold.applied_cover({"key": "k", "text": "SLA"}, applied) is None


def test_a_parent_technique_covers_its_sub_techniques_6051() -> None:
    assert fold.technique_covers("T1016", "T1016.001")
    assert fold.technique_covers("T1016.001", "T1016.001")
    assert not fold.technique_covers("T1016.001", "T1016")
    assert not fold.technique_covers("T1016.001", "T1016.002")
    assert not fold.technique_covers("T101", "T1016")
    assert not fold.technique_covers("", "T1016")
    applied = [fold.Applied("T1016", "", "detection rule applied on the case")]
    entry = {"key": "k", "technique": "T1016.001", "root_cause": "no_rule", "rule_draft": "x"}
    assert fold.applied_cover(entry, applied) == applied[0]
    assert fold.applied_cover({**entry, "technique": "T1057"}, applied) is None
    # A decision whose approved change names the parent decides the folded sub-technique draft.
    assert fold.covered_by_decision(entry, {"changes": [{"technique": "T1016 System Network Configuration"}]})
    assert not fold.covered_by_decision(entry, {"changes": [{"technique": "T1016.002"}]})


def test_an_applied_detection_rule_names_the_techniques_of_its_pushed_text_6051() -> None:
    found = fold.applied_rule_changes("title: Net config discovery\ntags: [attack.t1016, T1016.001, T1016]", "Defender")
    assert [a.technique for a in found] == ["T1016", "T1016.001"]
    assert all(a.root_cause == "" and "via Defender" in a.evidence for a in found)
    assert fold.applied_rule_changes("a rule naming no technique") == []


def test_a_redrafted_folded_card_replaces_its_superseded_draft_6051() -> None:
    decision = SimpleNamespace(id=uuid.uuid4(), title="D", status="blocked", payload={}, ask=None, description="")
    first = {"technique": "T1016.001", "root_cause": "no_rule", "severity": "medium"}
    fold.note_folded_card(decision, key="k", payload=first, title="Gap", description="level: medium", now=NOW)
    noted = decision.description
    fold.note_folded_card(
        decision, key="k", payload={**first, "severity": "low"}, title="Gap", description="level: low", now=NOW
    )
    kept = decision.payload[fold.FOLDED_ARTEFACTS_KEY]
    assert len(kept) == 1
    assert kept[0]["text"] == "level: low"
    assert kept[0][fold.ARTEFACT_PAYLOAD_FIELD]["severity"] == "low"
    # One note only: the redraft is not a second fold.
    assert decision.description == noted


def test_the_folded_artefact_keeps_the_cards_ask_and_payload() -> None:
    ask = {
        "question": "Deploy the drafted rule?",
        "options": [
            {"key": "done", "label": "Deploy", "effect": "Deployed alert-only, then re-tested."},
            {"key": "accept_unmet", "label": "Accept as residual risk", "effect": ACCEPT_EFFECT},
        ],
        "recommendation": "done",
    }
    payload = {"technique": "T1003.001", "control": "EDR rule", "answer": {"option": "x"}, "_dispatch_attempts": 2}
    entry = fold.folded_artefact("k", payload, "Gap", "Drafted rule", ask)
    assert entry[fold.ARTEFACT_ASK_FIELD]["options"][1]["effect"] == ACCEPT_EFFECT
    assert entry[fold.ARTEFACT_PAYLOAD_FIELD] == {"technique": "T1003.001", "control": "EDR rule"}
    # A payload over the cap keeps its drafted fields alone, never a cut JSON.
    big = fold.folded_artefact("k", {"technique": "T1", "blob": "x" * (fold.ARTEFACT_PAYLOAD_CAP + 1)}, "G", "D")
    assert fold.ARTEFACT_PAYLOAD_FIELD not in big and big["technique"] == "T1"
    assert fold.ARTEFACT_ASK_FIELD not in fold.folded_artefact("k", payload, "G", "D", None)


def test_a_refiled_card_is_never_folded() -> None:
    assert fold.is_refiled({fold.REFILED_FROM_KEY: str(uuid.uuid4())})
    assert not fold.is_refiled({"technique": "T1"})
    assert not fold.is_refiled(None)


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("refile5741", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"r-{uuid.uuid4().hex[:8]}@test.local", full_name="R", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.flush()
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title="Harden EDR",
            remediation_kind="upgrade",
            keys=["upgrade:edr@5741"],
            pinned_issues=[],
            state="waiting_decision",
            state_since=NOW,
        )
        session.add(case)
        await session.commit()
    await add_owner(sessions, user.id)
    return {"user": user, "case": case.id, "asset": uuid.uuid4()}


async def _decision(world: dict[str, Any], key: str) -> dict[str, Any]:
    return await wi.create_work_item(
        user_id=str(world["user"].id),
        title="Decide the case",
        description="brief",
        correlation_key=key,
        payload={"ctem_case_id": str(world["case"])},
        owner_agent_id=owner_of(world["user"].id),
        needs_human=True,
        ask={
            "question": "Apply the remediation?",
            "context": "The case's own change.",
            "options": [{"key": "A", "label": "Apply"}, {"key": "B", "label": "Reject"}],
            "recommendation": "A",
        },
        writer=WRITER,
    )


def _gap_ask(technique: str) -> dict[str, Any]:
    return {
        "question": f"Deploy the drafted detection rule for {technique}?",
        "context": "A detection gap of the case: the simulation ran and nothing alerted.",
        "options": [
            {"key": "done", "label": "Deploy the rule", "effect": "Deployed alert-only, then re-tested."},
            {"key": "accept_unmet", "label": "Accept as residual risk", "effect": ACCEPT_EFFECT},
            {"key": "declined", "label": "Decline", "effect": "Nothing is deployed; the gap stays open."},
        ],
        "recommendation": "accept_unmet",
    }


async def _gap_card(world: dict[str, Any], technique: str, cause: str) -> dict[str, Any]:
    return await wi.create_work_item(
        user_id=str(world["user"].id),
        title=f"Detection gap {technique} {cause}",
        description=f"Root cause: {cause}. Drafted rule for {technique}: process where name == {technique}",
        correlation_key=_gap_key(world["asset"], technique, cause),
        payload={
            "ctem_case_id": str(world["case"]),
            "asset_id": str(world["asset"]),
            "technique": technique,
            "root_cause": cause,
            "control": "EDR detection rule",
            "remediation": f"Deploy the rule for {technique}",
            "missing": ["detection"],
        },
        owner_agent_id=owner_of(world["user"].id),
        needs_human=True,
        ask=_gap_ask(technique),
        writer=WRITER,
    )


async def _answer(sessions: Any, item_id: str, option: str) -> None:
    async with sessions() as session:
        stored = await session.get(WorkItem, uuid.UUID(item_id))
        assert stored is not None
        stored.payload = {**(stored.payload or {}), "answer": {"option": option, "label": option}}
        await session.commit()


async def _gap_applied(sessions: Any, world: dict[str, Any], technique: str, cause: str) -> None:
    """The detection desk deployed the case's rule for *technique* and recorded the gap answer (done)."""
    key = f"{world['asset']}:{technique}:{cause}"
    async with sessions() as session:
        session.add_all(
            [
                CtemCaseEvent(
                    case_id=world["case"],
                    actor="desk",
                    kind="detection_gap",
                    at=NOW,
                    from_value=key,
                    to_value=cause,
                    reason="Deploy the rule",
                    evidence=json.dumps(
                        {"technique": technique, "rule_draft": f"title: Rule {technique}\nlevel: high"}
                    ),
                ),
                CtemCaseEvent(
                    case_id=world["case"],
                    actor="desk",
                    kind="detection_gap",
                    at=NOW + timedelta(minutes=1),
                    from_value=key,
                    to_value="answered:done",
                    # After the proposal: the view reads the gap events oldest first.
                    reason="case decision approved",
                ),
            ]
        )
        await session.commit()


async def _open_cards(sessions: Any) -> dict[str, WorkItem]:
    async with sessions() as session:
        rows = await session.execute(
            select(WorkItem).where(WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES), WorkItem.needs_human.is_(True))
        )
        return {str(r.correlation_key): r for r in rows.scalars()}


async def _case_notes(sessions: Any, world: dict[str, Any]) -> str:
    async with sessions() as session:
        notes = (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == world["case"]))).scalars()
        return " ".join(str(n.reason or "") for n in notes)


@pytest.mark.integration
async def test_a_folded_draft_the_case_already_applied_is_not_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A card filed after the decision is folded at create (#4388): no row, only the decision's note."""
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        host = await _decision(world, f"ctem:remediation:{world['case']}")
        card = await _gap_card(world, "T1059.001", "no_rule")
        assert card["folded_into"] == host["id"]
        await _gap_applied(sessions, world, "T1059.001", "no_rule")
        await _answer(sessions, host["id"], "A")
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)

        key = _gap_key(world["asset"], "T1059.001", "no_rule")
        async with sessions() as session:
            rows = (await session.execute(select(WorkItem).where(WorkItem.correlation_key == key))).scalars().all()
            # Folded at create, the card never existed as a row; it is not re-filed either.
            assert rows == []
        assert "already applied on the case, not asked again (#5741)" in await _case_notes(sessions, world)


@pytest.mark.integration
async def test_an_absorbed_card_the_case_already_applied_is_settled_with_a_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A card filed before the decision is absorbed (#5558): its platform cancel says what settled it."""
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        card = await _gap_card(world, "T1059.001", "no_rule")
        assert "folded_into" not in card
        host = await _decision(world, f"ctem:remediation:{world['case']}")
        key = _gap_key(world["asset"], "T1059.001", "no_rule")
        assert key not in await _open_cards(sessions), "the decision absorbs the card filed before it"
        await _gap_applied(sessions, world, "T1059.001", "no_rule")
        await _answer(sessions, host["id"], "A")
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)

        assert key not in await _open_cards(sessions)
        async with sessions() as session:
            rows = (await session.execute(select(WorkItem).where(WorkItem.correlation_key == key))).scalars().all()
            assert [r.status for r in rows] == ["cancelled"]
            assert fold.is_platform_cancel(rows[0].payload)
            assert "Settled (#5741)" in (rows[0].description or "")
        assert "already applied on the case, not asked again (#5741)" in await _case_notes(sessions, world)


@pytest.mark.integration
async def test_a_refiled_draft_keeps_the_cards_own_ask_and_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        host = await _decision(world, f"ctem:remediation:{world['case']}")
        await _gap_card(world, "T1547.001", "no_rule")
        # The case applied a rule on another technique: it overlaps nothing of T1547.001.
        await _gap_applied(sessions, world, "T1059.001", "no_rule")
        await _answer(sessions, host["id"], "A")
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)

        cards = await _open_cards(sessions)
        refiled = cards[_gap_key(world["asset"], "T1547.001", "no_rule")]
        ask = refiled.ask or {}
        assert ask["question"] == "Deploy the drafted detection rule for T1547.001?"
        assert [o["key"] for o in ask["options"]] == ["done", "accept_unmet", "declined"]
        assert ask["options"][1]["effect"] == ACCEPT_EFFECT
        assert ask["recommendation"] == "accept_unmet"
        # #6099: the card names no decision id; the full context does.
        assert host["id"] not in ask["context"] and "nothing alerted" in ask["context"]
        assert host["id"] in ask["context_full"]
        assert host["id"] in (refiled.blocked_reason or "")
        payload = refiled.payload or {}
        assert payload["control"] == "EDR detection rule"
        assert payload["remediation"] == "Deploy the rule for T1547.001"
        assert payload["missing"] == ["detection"]
        assert payload[fold.REFILED_FROM_KEY] == host["id"]


@pytest.mark.integration
async def test_a_refiled_card_is_not_folded_and_never_refiled_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        first = await _decision(world, f"ctem:remediation:{world['case']}")
        await _gap_card(world, "T1003.001", "no_response")
        await _answer(sessions, first["id"], "A")
        await wi.complete_work_item(first["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)
        key = _gap_key(world["asset"], "T1003.001", "no_response")
        refiled = (await _open_cards(sessions))[key]

        # A new decision of the same case: the re-filed card stays its own card.
        second = await _decision(world, f"ctem:validation:{world['case']}")
        assert key in await _open_cards(sessions)
        async with sessions() as session:
            stored = await session.get(WorkItem, uuid.UUID(second["id"]))
            assert stored is not None
            assert not fold.has_folded_artefacts(stored.correlation_key, stored.payload)
        # A card filed again under the key while the re-filed one is open is not folded either.
        again = await _gap_card(world, "T1003.001", "no_response")
        assert "folded_into" not in again
        assert again["id"] != str(refiled.id), "create_work_item does not dedupe by key unless asked"

        # Even if the key reached another ended decision (an older fold), it is never re-filed a second time.
        async with sessions() as session:
            older = WorkItem(
                id=uuid.uuid4(),
                user_id=world["user"].id,
                title="An older decision",
                description="brief",
                payload={
                    "ctem_case_id": str(world["case"]),
                    fold.FOLDED_ARTEFACTS_KEY: [{"key": key, "title": "Gap", "text": "x", "technique": "T1003.001"}],
                },
                status="done",
                priority="high",
                correlation_key=f"ctem:remediation:{world['case']}:older",
                source="agent",
                last_activity_at=NOW,
            )
            session.add(older)
            live = await session.get(WorkItem, refiled.id)
            assert live is not None
            live.status = "done"
            await session.commit()
            assert await fold.refile_folded_changes(session, older, now=NOW) == []
            await session.commit()
        async with sessions() as session:
            count = (
                (
                    await session.execute(
                        select(WorkItem).where(
                            WorkItem.correlation_key == key, WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES)
                        )
                    )
                )
                .scalars()
                .all()
            )
            # One open card for the key: the second card (or the existing one, if a dedupe returned it).
            assert [c.id for c in count] == [uuid.UUID(again["id"])]
            assert refiled.id not in {c.id for c in count}


@pytest.mark.integration
async def test_a_refiled_card_closes_when_the_case_applies_its_change_later(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        host = await _decision(world, f"ctem:remediation:{world['case']}")
        await _gap_card(world, "T1021.002", "no_rule")
        await _answer(sessions, host["id"], "A")
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)
        key = _gap_key(world["asset"], "T1021.002", "no_rule")
        assert key in await _open_cards(sessions)
        # The desk records the apply after the decision ended.
        await _gap_applied(sessions, world, "T1021.002", "no_rule")
        assert await fold.settle_refiled_after_answer(world["case"], now=NOW) == 1
        assert key not in await _open_cards(sessions)


async def _rule_applied(sessions: Any, world: dict[str, Any], pushed: str) -> None:
    """The loop deployed a rule and recorded it with update_ctem_case applied_change (#6051): no gap answer."""
    async with sessions() as session:
        session.add(
            CtemCaseEvent(
                case_id=world["case"],
                actor="loop",
                kind="applied_change",
                at=NOW + timedelta(minutes=2),
                from_value="Microsoft Defender",
                to_value="detection_rule",
                reason=pushed,
                evidence=json.dumps({"ids": ["rule-1"], "rollback": "delete rule-1"}),
            )
        )
        await session.commit()


@pytest.mark.integration
async def test_a_folded_draft_the_case_recorded_as_applied_change_is_not_asked_again_6051(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        host = await _decision(world, f"ctem:f1:case-mobilize:{world['case']}")
        await _gap_card(world, "T1016.001", "no_rule")
        await _gap_card(world, "T1057", "no_rule")
        # The approved rule names the parent technique; the loop applied it, no gap answer.
        await _rule_applied(sessions, world, "title: Network configuration discovery\ntags: attack.T1016\nlevel: low")
        await _answer(sessions, host["id"], "A")
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)

        cards = await _open_cards(sessions)
        assert _gap_key(world["asset"], "T1016.001", "no_rule") not in cards
        # Another technique is still asked again.
        assert _gap_key(world["asset"], "T1057", "no_rule") in cards
        notes = await _case_notes(sessions, world)
        assert "already applied on the case" in notes and "detection rule applied on the case" in notes


def test_a_detection_rule_never_covers_a_missing_prevention_7568() -> None:
    rule = fold.applied_rule_changes("tags: attack.T1111", "Microsoft Defender")
    entry = {"key": "k", "technique": "T1111", "root_cause": "no_response", "remediation": "Block it"}
    assert fold.applied_cover(entry, rule) is None
    # The rule is still named on the card, and it says no cause it does not know.
    assert fold.applied_overlaps(entry, rule) == rule
    line = fold._overlap_line(rule)
    assert "detection rule applied on the case via Microsoft Defender (T1111)" in line
    # Any other cause, or none recorded on the draft, reads as before (#6051).
    for cause in ("no_rule", "no_log", ""):
        assert fold.applied_cover({**entry, "root_cause": cause}, rule) == rule[0]
    # The rule never hides the change recorded for the missing prevention itself.
    own = fold.Applied("T1111", "no_response", "detection gap k answered done")
    assert fold.applied_cover(entry, [*rule, own]) == own


@pytest.mark.integration
@pytest.mark.parametrize(("cause", "asked_again"), [("no_response", True), ("no_rule", False)])
async def test_a_deployed_rule_settles_a_folded_no_rule_card_never_a_no_response_one_7568(
    monkeypatch: pytest.MonkeyPatch, cause: str, asked_again: bool
) -> None:
    """The rule makes the step detected: it is what reveals the missing prevention, not its fix."""
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        await _rule_applied(sessions, world, "title: MFA interception\ntags: attack.T1111")
        host = await _decision(world, f"ctem:validation:{world['case']}")
        card = await _gap_card(world, "T1111", cause)
        assert card["folded_into"] == host["id"]
        await _answer(sessions, host["id"], "A")
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="launched", writer=WRITER)

        key = _gap_key(world["asset"], "T1111", cause)
        notes = await _case_notes(sessions, world)
        async with sessions() as session:
            rows = (await session.execute(select(WorkItem).where(WorkItem.correlation_key == key))).scalars().all()
        if not asked_again:
            assert rows == []
            assert f"already applied on the case, not asked again (#5741): {key}" in notes
            return
        assert [r.status for r in rows] == ["blocked"] and rows[0].needs_human
        ask = rows[0].ask or {}
        assert ask["question"] == "Deploy the drafted detection rule for T1111?"
        assert [o["key"] for o in ask["options"]] == ["done", "accept_unmet", "declined"]
        assert "detection rule applied on the case via Microsoft Defender" in ask["context_full"]
        assert f"re-filed as their own cards: {key}." in notes
        assert "already applied on the case, not asked again" not in notes


@pytest.mark.integration
async def test_an_open_refiled_no_response_card_outlives_a_rule_on_its_technique_7568(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        host = await _decision(world, f"ctem:validation:{world['case']}")
        await _gap_card(world, "T1111", "no_response")
        await _answer(sessions, host["id"], "A")
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="launched", writer=WRITER)
        key = _gap_key(world["asset"], "T1111", "no_response")
        assert key in await _open_cards(sessions)
        await _rule_applied(sessions, world, "tags: attack.T1111")
        assert await fold.settle_refiled_after_answer(world["case"], now=NOW) == 0
        assert key in await _open_cards(sessions)
        # The gap's own answer still closes it.
        await _gap_applied(sessions, world, "T1111", "no_response")
        assert await fold.settle_refiled_after_answer(world["case"], now=NOW) == 1
        assert key not in await _open_cards(sessions)


async def _production_change_applied(sessions: Any, world: dict[str, Any], technique: str, cause: str) -> None:
    """A production change decision of a rule, answered apply and done, that lists the case's gap."""
    async with sessions() as session:
        session.add(
            WorkItem(
                id=uuid.uuid4(),
                user_id=world["user"].id,
                title="Change the rule",
                description="brief",
                payload={
                    "ctem_case_id": str(world["case"]),
                    "changes": [{"case_id": str(world["case"]), "technique": technique, "root_cause": cause}],
                    "answer": {"option": "apply"},
                },
                status="done",
                priority="high",
                correlation_key=f"{fold.RULE_CHANGE_PREFIX}rule-1",
                source="agent",
                last_activity_at=NOW,
            )
        )
        await session.commit()


async def _response_action_applied(sessions: Any, world: dict[str, Any], technique: str, _cause: str) -> None:
    """A response action on the existing rule (#5530): its ``changes`` entry names no root cause."""
    await _production_change_applied(sessions, world, technique, "")


@pytest.mark.integration
async def test_the_response_action_the_desk_files_covers_its_no_response_gap_7568(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The payload ``record_ctem_case_detection_gap`` writes, read back by ``applied_on_case`` once applied."""
    _gate_env(monkeypatch, waits=True)
    await _propose(desk_env, SIM_X, "T1111")
    [filed] = desk_env.items.values()
    async with _database() as sessions:
        world = await _world(sessions)
        payload = json.loads(json.dumps(filed["payload"]).replace(str(desk_env.case.id), str(world["case"])))
        await _rule_applied(sessions, world, "tags: attack.T1111")
        async with sessions() as session:
            session.add(
                WorkItem(
                    id=uuid.uuid4(),
                    user_id=world["user"].id,
                    title=filed["title"],
                    description="brief",
                    payload={**payload, "answer": {"option": "apply"}},
                    status="done",
                    priority="high",
                    correlation_key=filed["correlation_key"],
                    source="agent",
                    last_activity_at=NOW,
                )
            )
            await session.commit()
            applied = await fold.applied_on_case(session, world["case"])
        entry = {"key": "k", "technique": "T1111", "root_cause": "no_response", "remediation": "Block it"}
        cover = fold.applied_cover(entry, applied)
        assert cover is not None and "rule change decision" in cover.evidence


@pytest.mark.integration
@pytest.mark.parametrize("record", [_gap_applied, _production_change_applied, _response_action_applied])
async def test_a_no_response_change_applied_for_that_cause_is_not_asked_again_7568(
    monkeypatch: pytest.MonkeyPatch, record: Any
) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        await _rule_applied(sessions, world, "tags: attack.T1111")
        host = await _decision(world, f"ctem:validation:{world['case']}")
        await _gap_card(world, "T1111", "no_response")
        await record(sessions, world, "T1111", "no_response")
        await _answer(sessions, host["id"], "A")
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="launched", writer=WRITER)

        key = _gap_key(world["asset"], "T1111", "no_response")
        assert key not in await _open_cards(sessions)
        notes = await _case_notes(sessions, world)
        assert f"already applied on the case, not asked again (#5741): {key}" in notes
        # The note names the change made for the missing prevention, not the detection rule.
        assert "detection rule applied on the case" not in notes


@pytest.mark.integration
async def test_a_refiled_card_closes_when_an_applied_change_covers_it_6051(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        host = await _decision(world, f"ctem:remediation:{world['case']}")
        await _gap_card(world, "T1016.001", "no_rule")
        await _answer(sessions, host["id"], "A")
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)
        key = _gap_key(world["asset"], "T1016.001", "no_rule")
        assert key in await _open_cards(sessions)
        await _rule_applied(sessions, world, "tags: attack.T1016")
        assert await fold.settle_refiled_after_answer(world["case"], now=NOW) == 1
        assert key not in await _open_cards(sessions)
