"""#5122: the PIR desk case fold finds a threat's case by its name (closed included), prefers the card's own
threat, leaves a no-threat draft or rule outside cases (#5875 D, replacing #5122's subject case), links
agent-owned cards, and reports where agents read.

The PostgreSQL tests run against a scratch database (``integration`` marker), no OpenCTI: each passes its
own entity reader.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models import decision_hooks
from app.models.ctem_case import CtemCase
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import pir_desk_case_fold as pir
from app.services import work_item_case_decision_fold as fold
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

NOW = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
GROUP = "a1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5b"
MALWARE = "b1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5c"
CAMPAIGN = "c1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5d"
DRAFT = "d7a1b2c3-1111-4000-8000-cccccccccccc"
RULE = "c0ffee00-2222-4222-8333-dddddddddddd"


# -- pure ------------------------------------------------------------------------------------------


def test_the_card_s_own_threat_comes_first() -> None:
    nodes = [
        {"id": MALWARE, "entity_type": "Malware"},
        {"id": CAMPAIGN, "entity_type": "Campaign"},
        {"id": GROUP, "entity_type": "Intrusion-Set"},
    ]
    assert [oid for oid, _ in pir.threats_of(nodes)] == [GROUP, CAMPAIGN, MALWARE]
    assert pir.threat_rank("intrusion-set") == 0 and pir.threat_rank("threat-actor-group") == 1
    assert pir.threat_rank("campaign") == 2 and pir.threat_rank("malware") == 3
    assert pir.threat_rank("report") == len(pir._THREAT_RANK)


def test_a_name_key_tail_is_the_normalized_name() -> None:
    assert pir.name_key_tail("  APT  41 ") == "threat/apt 41"
    assert pir.name_key_tail("") == ""


def test_the_new_counts_are_reported() -> None:
    for key in ("outside_cases", "agent_owned_linked"):
        assert key in pir.COUNT_KEYS
    assert "subject_cases" not in pir.COUNT_KEYS
    # No version bump: no boot repair of data only post-tag builds wrote (#5122, Sam's rule after #5126).
    assert pir.UPGRADE_REPAIR_VERSION == "5088.2"


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("pirfold5122", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _people(sessions: Any) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="P", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.commit()
    await add_owner(sessions, user.id)
    return {"org": org.id, "user": user}


async def _case(
    sessions: Any,
    world: dict[str, Any],
    key: str,
    *,
    state: str = "new",
    resolution: str | None = None,
    created: datetime = NOW,
) -> uuid.UUID:
    async with sessions() as session:
        case = CtemCase(
            organization_id=world["org"],
            vertical="cyber",
            title="Respond to it",
            remediation_kind="manual",
            keys=[key],
            pinned_issues=[],
            state=state,
            state_since=NOW,
            resolution_kind=resolution,
            created_at=created,
        )
        session.add(case)
        await session.commit()
        return case.id


async def _card(sessions: Any, world: dict[str, Any], key: str, *, agent_owned: bool = False) -> uuid.UUID:
    async with sessions() as session:
        card = WorkItem(
            id=uuid.uuid4(),
            user_id=world["user"].id,
            title="PIR desk card",
            description="Decide.",
            payload={},
            status="open" if agent_owned else "blocked",
            priority="high",
            correlation_key=key,
            needs_human=not agent_owned,
            waits_for_user_id=None if agent_owned else world["user"].id,
            owner_agent_id=uuid.UUID(owner_of(world["user"].id)) if agent_owned else None,
            ask=None
            if agent_owned
            else {"question": "Decide?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
            source="agent",
            last_activity_at=NOW,
        )
        session.add(card)
        await session.commit()
        return card.id


def _reader(**answers: pir.EntityRead) -> pir.EntityReader:
    async def read(db: Any, item: Any, card: pir.Card) -> pir.EntityRead:
        return answers.get(card.kind, pir.EntityRead(error="not read"))

    return read


async def _repair(sessions: Any, read: pir.EntityReader) -> dict[str, Any]:
    async with sessions() as session:
        counts = await pir.fold_pir_desk_cards(session, now=NOW, read=read)
        await session.commit()
        return counts


async def _cases(sessions: Any) -> list[CtemCase]:
    async with sessions() as session:
        return list((await session.execute(select(CtemCase))).scalars().all())


@pytest.mark.integration
async def test_a_draft_on_a_threat_closed_not_relevant_under_its_name_is_cancelled_and_opens_no_case() -> None:
    """Fault 1: the closed case is keyed ``manual:threat/<name>`` (before #4953), the card stages the id."""
    async with _database() as sessions:
        world = await _people(sessions)
        closed = await _case(sessions, world, "manual:threat/apt41", state="resolved", resolution="not_relevant")
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        read = _reader(draft=pir.EntityRead(threats=((GROUP, "intrusion-set"),), names=((GROUP, "APT41"),)))
        counts = await _repair(sessions, read)
        assert counts["cancelled_not_relevant"] == 1 and counts["opened"] == 0, counts
        (case,) = await _cases(sessions)
        assert case.id == closed and f"manual:threat/opencti:{GROUP}" in case.keys
        async with sessions() as session:
            ended = await session.get(WorkItem, draft)
            assert ended is not None and ended.status == "cancelled" and fold.is_platform_cancel(ended.payload)
            assert ended.payload["ctem_case_id"] == str(closed)


@pytest.mark.integration
async def test_a_draft_staging_a_group_and_its_malware_joins_the_group_case_not_the_older_malware_case() -> None:
    """Fault 2: an older case on the malware the group uses never takes the card."""
    async with _database() as sessions:
        world = await _people(sessions)
        await _case(sessions, world, f"manual:threat/opencti:{MALWARE}", created=datetime(2026, 11, 1, tzinfo=UTC))
        group_case = await _case(sessions, world, f"manual:threat/opencti:{GROUP}")
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        read = _reader(draft=pir.EntityRead(threats=((MALWARE, "malware"), (GROUP, "intrusion-set"))))
        counts = await _repair(sessions, read)
        assert counts["unresolved"] == 0, counts
        async with sessions() as session:
            card = await session.get(WorkItem, draft)
            assert card is not None and card.payload["ctem_case_id"] == str(group_case)


@pytest.mark.integration
async def test_a_draft_staging_a_group_with_no_case_opens_the_group_case_not_the_malware_one() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        read = _reader(draft=pir.EntityRead(threats=((MALWARE, "malware"), (GROUP, "intrusion-set"))))
        counts = await _repair(sessions, read)
        assert counts["opened"] == 1, counts
        (case,) = await _cases(sessions)
        assert f"manual:threat/opencti:{GROUP}" in case.keys


@pytest.mark.integration
async def test_a_hits_card_whose_rule_indicates_no_threat_opens_no_case() -> None:
    """#5875 D: a no-threat rule has no subject that brings context: no case, the card stays outside cases."""
    async with _database() as sessions:
        world = await _people(sessions)
        hits = await _card(sessions, world, f"opencti:pir-desk:followup:hits:{RULE}")
        gone = pir.EntityRead(gone=f"rule {RULE} indicates no threat", no_threat=True)
        read = _reader(hits=gone)
        counts = await _repair(sessions, read)
        assert counts["opened"] == 0 and counts["unresolvable"] == 1, counts
        assert await _cases(sessions) == []
        async with sessions() as session:
            card = await session.get(WorkItem, hits)
            assert card is not None and card.status == "blocked" and card.needs_human
            assert "ctem_case_id" not in card.payload
        await _repair(sessions, read)
        assert await _cases(sessions) == []


@pytest.mark.integration
async def test_a_draft_that_stages_no_threat_opens_no_case_and_stays_for_a_person() -> None:
    """#5875 acceptance 5: the card stays in Waiting for you, outside any case."""
    async with _database() as sessions:
        world = await _people(sessions)
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        read = _reader(draft=pir.EntityRead(gone=f"draft {DRAFT} stages no threat", no_threat=True))
        counts = await _repair(sessions, read)
        assert counts["opened"] == 0 and counts["unresolvable"] == 1, counts
        assert await _cases(sessions) == []
        async with sessions() as session:
            card = await session.get(WorkItem, draft)
            assert card is not None and card.needs_human and card.status == "blocked"
            assert "ctem_case_id" not in card.payload


@pytest.mark.integration
async def test_an_agent_owned_followup_is_linked_to_its_threat_case_and_left_to_its_agent() -> None:
    """Sam's decision on #5122: a desk card on a threat sits on that threat's case whoever owns it."""
    async with _database() as sessions:
        world = await _people(sessions)
        case_id = await _case(sessions, world, f"manual:threat/opencti:{GROUP}")
        card_id = await _card(sessions, world, f"opencti:pir-desk:followup:{GROUP}", agent_owned=True)
        read = _reader(followup=pir.EntityRead(threats=((GROUP, "intrusion-set"),)))
        counts = await _repair(sessions, read)
        assert counts["agent_owned_linked"] == 1 and counts["folded"] == 0, counts
        async with sessions() as session:
            card = await session.get(WorkItem, card_id)
            assert card is not None and card.payload["ctem_case_id"] == str(case_id)
            assert card.status == "open" and card.owner_agent_id is not None
        again = await _repair(sessions, read)
        assert again["agent_owned_linked"] == 0


@pytest.mark.integration
async def test_an_agent_owned_card_turned_needs_human_after_the_marker_is_handled_by_the_next_pass() -> None:
    """Comment 2 of #5122: the pass after the boot (the periodic one) treats it as a waiting card."""
    async with _database() as sessions:
        world = await _people(sessions)
        await _case(sessions, world, f"manual:threat/opencti:{GROUP}", state="resolved", resolution="fixed")
        card_id = await _card(sessions, world, f"opencti:pir-desk:followup:{GROUP}", agent_owned=True)
        read = _reader(followup=pir.EntityRead(threats=((GROUP, "intrusion-set"),)))
        first = await _repair(sessions, read)
        assert first["agent_owned_linked"] == 1 and first["unresolved"] == 0, first
        async with sessions() as session:
            card = await session.get(WorkItem, card_id)
            assert card is not None
            card.needs_human = True
            card.waits_for_user_id = world["user"].id
            await session.commit()
        second = await _repair(sessions, read)
        assert second["kept_closed"] == 1, second


async def _stamp(sessions: Any, card_id: uuid.UUID, reason: str) -> None:
    async with sessions() as session:
        card = await session.get(WorkItem, card_id)
        assert card is not None
        card.payload = {pir.UNRESOLVABLE_KEY: {"version": pir.UPGRADE_REPAIR_VERSION, "reason": reason}}
        await session.commit()


@pytest.mark.integration
async def test_a_card_stamped_no_threat_stays_outside_cases() -> None:
    """#5875 D: the pre-#5138 no-threat stamp is final again: no subject case is opened for it."""
    async with _database() as sessions:
        world = await _people(sessions)
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        await _stamp(sessions, draft, f"draft {DRAFT} stages no threat")
        counts = await _repair(sessions, _reader())
        assert counts["unresolvable"] == 1 and counts["opened"] == 0, counts
        assert await _cases(sessions) == []


@pytest.mark.integration
async def test_a_subject_case_opened_before_5875_is_left_as_it_is() -> None:
    """#5875: existing subject cases stay; a card already linked to one keeps its link."""
    async with _database() as sessions:
        world = await _people(sessions)
        subject = await _case(sessions, world, f"manual:pir-desk-draft/{DRAFT}")
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        async with sessions() as session:
            card = await session.get(WorkItem, draft)
            assert card is not None
            card.payload = {"ctem_case_id": str(subject)}
            await session.commit()
        await _repair(sessions, _reader())
        (case,) = await _cases(sessions)
        assert case.id == subject and case.keys == [f"manual:pir-desk-draft/{DRAFT}"]
        async with sessions() as session:
            card = await session.get(WorkItem, draft)
            assert card is not None and card.payload["ctem_case_id"] == str(subject)


@pytest.mark.integration
async def test_a_card_stamped_gone_stays_unresolvable() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        await _stamp(sessions, draft, f"draft {DRAFT} is gone (validated or deleted)")
        counts = await _repair(sessions, _reader())
        assert counts["unresolvable"] == 1 and counts["opened"] == 0, counts
        assert await _cases(sessions) == []


@pytest.mark.integration
async def test_a_rolling_filing_draft_card_is_never_linked_or_folded() -> None:
    """#5875 C: a filing card stays outside cases even when its draft names a threat with an open case."""
    async with _database() as sessions:
        world = await _people(sessions)
        await _case(sessions, world, f"manual:threat/opencti:{GROUP}")
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        async with sessions() as session:
            card = await session.get(WorkItem, draft)
            assert card is not None
            card.payload = {"draft_scope": "filing", "pir_id": "pir-1"}
            await session.commit()
        read = _reader(draft=pir.EntityRead(threats=((GROUP, "intrusion-set"),)))
        counts = await _repair(sessions, read)
        assert counts["outside_cases"] == 1 and counts["linked"] == 0 and counts["folded"] == 0, counts
        async with sessions() as session:
            card = await session.get(WorkItem, draft)
            assert card is not None and card.needs_human and "ctem_case_id" not in card.payload


# -- report ----------------------------------------------------------------------------------------


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def set(self, key: str, value: Any, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True


async def test_the_last_report_is_readable_with_the_marker_state(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as redis_module

    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", _client)
    assert await pir.last_report() is None
    counts = {name: 0 for name in pir.COUNT_KEYS} | {"unresolved": 1, "unresolved_ids": ["x"]}
    await pir.write_last_report(counts, source="boot", marker=False)
    report = await pir.last_report()
    assert report is not None and report["version"] == pir.UPGRADE_REPAIR_VERSION and report["source"] == "boot"
    assert report["counts"]["unresolved"] == 1 and report["unresolved_ids"] == ["x"]
    assert report["marker_set"] is False and report["marker_written"] is False
    fake.data[pir.UPGRADE_MARKER_KEY] = "done"
    assert (await pir.last_report() or {})["marker_set"] is True
    assert json.loads(fake.data[pir.LAST_REPORT_KEY])["counts"]["unresolved"] == 1


async def test_the_periodic_pass_runs_once_per_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as redis_module

    fake = _Redis()
    runs: list[str] = []

    async def _client() -> _Redis:
        return fake

    async def _once(source: str) -> dict[str, Any]:
        runs.append(source)
        return {}

    monkeypatch.setattr(redis_module, "redis_client", _client)
    monkeypatch.setattr(pir, "_fold_once", _once)
    await pir.run_periodic_pass()
    await pir.run_periodic_pass()
    assert runs == ["periodic"]
