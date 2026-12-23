"""A conditional work item write: ``expect_updated_at`` (#4928).

Two PIR desk runs extending one OpenCTI draft each rewrote the draft's
approval card from their own view, and the last writer won: the card no
longer named everything its Validate option approves. ``update_work_item``
now takes the ``updated_at`` the writer read and refuses the write, nothing
changed, when the item moved since; the writer re-reads and rebuilds, so the
final card names what both runs added.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

import app.services.work_item as wi_service
from app.services.company_managed_writes import person_writer
from tests.test_work_item_waiting_for_person_postgres import _row
from tests.test_work_item_workspace_scope_postgres import (
    _make_agent,
    _make_user,
    _pointed_at_db,
    _temp_database,
)

pytestmark = pytest.mark.integration


def _card(*objects: str) -> dict:
    named = ", ".join(objects)
    return {
        "question": "Validate this draft into the live data?",
        "context": f"The draft holds the standing case. Added since the card was created: {named}.",
        "options": [
            {"key": "validate", "label": "Validate", "effect": f"pushes {named} into the live case"},
            {"key": "discard", "label": "Discard", "effect": "drops the draft"},
        ],
        "recommendation": "validate",
    }


@pytest.mark.asyncio
async def test_a_stale_card_write_is_refused_and_the_retry_names_both_runs_additions() -> None:
    writer = person_writer(is_admin=False)
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="pir-desk@example.com")
            agent = await _make_agent(session)
            card = _row(
                person,
                title="approval",
                owner_agent_id=agent.id,
                status="blocked",
                needs_human=True,
                blocked_reason="validate the draft",
                ask=_card("report R"),
                correlation_key="opencti:pir-desk:approval:draft:d-1",
                description="brief",
            )
            session.add(card)
            await session.commit()
            card_id = str(card.id)

        async with _pointed_at_db(sessions):
            uid = str(person.id)
            # Both runs read the card before either writes.
            read = await wi_service.get_work_item(card_id, user_id=uid)
            seen = read["updated_at"]
            # Run A writes first, from the same read: accepted.
            first = await wi_service.update_work_item(
                card_id, user_id=uid, ask=_card("report R", "vulnerability V"), expect_updated_at=seen, writer=writer
            )
            assert "vulnerability V" in first["ask"]["context"]
            # Run B writes from its stale read: refused, nothing changed.
            with pytest.raises(ValueError, match="changed since your read"):
                await wi_service.update_work_item(
                    card_id, user_id=uid, ask=_card("report R", "rule S"), expect_updated_at=seen, writer=writer
                )
            kept = await wi_service.get_work_item(card_id, user_id=uid)
            assert "vulnerability V" in kept["ask"]["context"]
            assert "rule S" not in kept["ask"]["context"]
            # Run B re-reads the draft and the card, rebuilds from both and writes again.
            retried = await wi_service.update_work_item(
                card_id,
                user_id=uid,
                ask=_card("report R", "vulnerability V", "rule S"),
                expect_updated_at=kept["updated_at"],
                writer=writer,
            )
            context = retried["ask"]["context"]
            validate = next(o for o in retried["ask"]["options"] if o["key"] == "validate")
            for name in ("vulnerability V", "rule S"):
                assert name in context
                assert name in validate["effect"]
            # An answer moves the item too (#6542): a refresh built before it is refused and the answer stays.
            await wi_service.answer_work_item(card_id, user_id=uid, option="validate", writer=writer)
            assert retried is not None
            with pytest.raises(wi_service.WorkItemMovedError):
                await wi_service.update_work_item(
                    card_id,
                    user_id=uid,
                    note="refresh",
                    payload={"rule_draft": "new"},
                    expect_updated_at=retried["updated_at"],
                    writer=writer,
                )
            answered = await wi_service.get_work_item(card_id, user_id=uid)
            assert answered is not None
            assert answered["payload"]["answer"]["option"] == "validate"
            assert "rule_draft" not in answered["payload"]
            # A write with no guard keeps today's behaviour.
            free = await wi_service.update_work_item(card_id, user_id=uid, note="plain note", writer=writer)
            assert free is not None


def test_expect_updated_at_reads_iso_texts_and_refuses_a_non_time() -> None:
    assert wi_service.parse_expect_updated_at(None) is None
    assert wi_service.parse_expect_updated_at("  ") is None
    zulu = wi_service.parse_expect_updated_at("2026-12-11T09:56:42.746683Z")
    offset = wi_service.parse_expect_updated_at("2026-12-11T09:56:42.746683+00:00")
    naive = wi_service.parse_expect_updated_at("2026-12-11T09:56:42.746683")
    assert zulu == offset == naive == datetime(2026, 12, 11, 9, 56, 42, 746683, tzinfo=UTC)
    with pytest.raises(ValueError, match="not an ISO-8601 time"):
        wi_service.parse_expect_updated_at("revision 3")


def test_the_refusal_compares_the_stored_time_exactly() -> None:
    stored = datetime(2026, 12, 11, 9, 56, 42, tzinfo=UTC)

    class _Item:
        id = "item-1"
        updated_at = stored

    wi_service.refuse_moved_since_read(_Item(), stored)  # unchanged: no refusal
    with pytest.raises(ValueError, match="nothing was written"):
        wi_service.refuse_moved_since_read(_Item(), stored - timedelta(microseconds=1))
