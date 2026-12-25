"""Blocking an item on its own pull request is decided on the live head, not the recorded one (#6642).

Against a real PostgreSQL, through the service. The live read is a double: it
runs with no row locked (one of them writes the row, which would wait forever
on a lock), a refused write leaves the stored payload untouched, and the row is
decided as it stands once locked.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select, update

import app.models  # noqa: F401 - every table, for ALL_TABLES
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import work_item as wi_service
from app.services import work_item_pull_requests as prs_mod
from app.services.company_managed_writes import person_writer
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

pytestmark = pytest.mark.integration

WRITER = person_writer(is_admin=False)
REPO = "owner/name"
OLD, NEW, NEWEST = "a" * 40, "b" * 40, "c" * 40
REFS = [{"repo": REPO, "kind": "pull_request", "number": 12, "release_on": "merged_or_closed"}]


def _payload(conclusion: str = "failure", head: str = OLD) -> dict[str, Any]:
    runs = {"ci": {"status": "completed", "conclusion": conclusion}}
    ci = {"head_sha": head, "runs": runs, "dispatched": [f"{head}:{conclusion}:"]}
    return {"pull_requests": [{"repo": REPO, "number": 12, "state": "open", "head_sha": head, "ci": ci}]}


async def _member(sessions) -> str:
    user = User(id=uuid.uuid4(), email=f"m-{uuid.uuid4().hex[:8]}@test.local", full_name="Member", hashed_password="x")
    async with sessions() as db:
        db.add(user)
        await db.commit()
    await add_owner(sessions, user.id)
    return str(user.id)


async def _create(user_id: str, **fields: Any) -> dict[str, Any]:
    return await wi_service.create_work_item(
        user_id=user_id, title="Fix", owner_agent_id=owner_of(uuid.UUID(user_id)), writer=WRITER, **fields
    )


async def _row(sessions, item_id: str) -> WorkItem:
    async with sessions() as db:
        return (await db.execute(select(WorkItem).where(WorkItem.id == uuid.UUID(item_id)))).scalar_one()


@pytest.fixture
def reader(monkeypatch):
    """What GitHub answers, how often it was asked, and what happens during the read."""

    class _Reader:
        state: dict[str, Any] | None = None
        asked = 0
        during: Any = None

    out = _Reader()

    async def _read(_bindings, _user_id):
        out.asked += 1
        if out.during is not None:
            await out.during()
        return {} if out.state is None else {(REPO, 12): out.state}

    monkeypatch.setattr(prs_mod, "read_live_ci", _read)
    return out


async def test_the_block_is_decided_on_the_live_head(reader):
    async with scratch_database("redlive", tables=ALL_TABLES, extensions=("vector",)) as db:
        user_id = await _member(db.sessions)

        async def _block(item_id: str, **fields: Any) -> dict[str, Any] | None:
            return await wi_service.update_work_item(
                item_id, user_id=user_id, status="blocked", blocked_on_refs=REFS, writer=WRITER, **fields
            )

        # Accepted, and the binding holds what was read.
        for head, conclusion in ((NEW, "success"), (NEW, None), (OLD, "success"), (OLD, None)):
            reader.state = {"head_sha": head, "conclusion": conclusion}
            item = await _create(user_id, payload=_payload())
            blocked = await _block(item["id"])
            assert blocked is not None and blocked["status"] == "blocked"
            row = await _row(db.sessions, item["id"])
            assert row.payload["pull_requests"][0]["head_sha"] == head
            assert prs_mod.red_pull_requests(row.payload) == []
            assert row.claim_notes[-1]["text"].startswith("Read live as it was blocked: ")

        # Refused, and nothing is kept of the read: the red and its wake stay as recorded.
        for state, message in (
            ({"head_sha": NEW, "conclusion": "failure"}, "red on its head"),
            ({"head_sha": OLD, "conclusion": "failure"}, "red on its head"),
            (None, f"{OLD[:12]}.*could not be read"),
        ):
            reader.state = state
            item = await _create(user_id, payload=_payload())
            before = await _row(db.sessions, item["id"])
            with pytest.raises(ValueError, match=message):
                await _block(item["id"])
            after = await _row(db.sessions, item["id"])
            assert (after.status, after.payload) == ("open", before.payload)

        # A payload given with the write is brought to the live head too.
        reader.state = {"head_sha": NEW, "conclusion": "success"}
        item = await _create(user_id)
        assert await _block(item["id"], payload={**_payload(), "kept": 1})
        row = await _row(db.sessions, item["id"])
        assert row.payload["kept"] == 1 and row.payload["pull_requests"][0]["head_sha"] == NEW


async def test_the_row_is_decided_as_locked_when_it_moved_after_the_read(reader):
    async with scratch_database("redmoved", tables=ALL_TABLES, extensions=("vector",)) as db:
        user_id = await _member(db.sessions)
        reader.state = {"head_sha": NEW, "conclusion": "success"}

        async def _run(moved: dict[str, Any]) -> WorkItem:
            item = await _create(user_id, payload=_payload())

            async def _delivery() -> None:
                async with db.sessions() as session:
                    await session.execute(
                        update(WorkItem).where(WorkItem.id == uuid.UUID(item["id"])).values(payload=moved)
                    )
                    await session.commit()

            reader.during = _delivery
            try:
                await wi_service.update_work_item(
                    item["id"], user_id=user_id, status="blocked", blocked_on_refs=REFS, writer=WRITER
                )
            except ValueError as exc:
                assert "red on its head" in str(exc)
            return await _row(db.sessions, item["id"])

        # Another key written meanwhile is kept with the refreshed binding.
        row = await _run({**_payload(), "other": "kept"})
        assert row.status == "blocked" and row.payload["other"] == "kept"
        assert row.payload["pull_requests"][0]["head_sha"] == NEW
        # A push newer than the head read is never moved back: green accepted, red refused, as delivered.
        row = await _run(_payload("success", NEWEST))
        assert row.status == "blocked" and row.payload == _payload("success", NEWEST)
        row = await _run(_payload("failure", NEWEST))
        assert row.status == "open" and row.payload == _payload("failure", NEWEST)


async def test_the_creation_reads_live_and_nothing_else_is_read(reader):
    async with scratch_database("redcreate", tables=ALL_TABLES, extensions=("vector",)) as db:
        user_id = await _member(db.sessions)
        reader.state = {"head_sha": NEW, "conclusion": "success"}
        created = await _create(user_id, payload=_payload(), blocked_on_refs=REFS)
        assert created["status"] == "blocked" and reader.asked == 1
        assert (await _row(db.sessions, created["id"])).payload["pull_requests"][0]["head_sha"] == NEW

        reader.state = {"head_sha": NEW, "conclusion": "failure"}
        with pytest.raises(ValueError, match="red on its head"):
            await _create(user_id, payload=_payload(), blocked_on_refs=REFS)
        assert reader.asked == 2

        # Not red, waiting for a work item, or not landing blocked: no read.
        blocker = await _create(user_id)
        await _create(user_id, payload=_payload("success"), blocked_on_refs=REFS)
        await _create(user_id, payload=_payload(), blocked_on_refs=REFS, blocked_on=[blocker["id"]])
        item = await _create(user_id, payload=_payload())
        for fields in ({"note": "n"}, {"status": "in_progress"}, {"blocked_on": [blocker["id"]]}):
            await wi_service.update_work_item(item["id"], user_id=user_id, writer=WRITER, **fields)
        # It waits for a work item already: the references added to it are not read either.
        await wi_service.update_work_item(item["id"], user_id=user_id, blocked_on_refs=REFS, writer=WRITER)
        assert reader.asked == 2
