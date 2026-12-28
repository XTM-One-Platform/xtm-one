"""A pull request or issue closing releases the work items blocked on it.

Against a real PostgreSQL (``tests/scratch_database.py``), as a non-admin
(rule 19). One ``pull_request`` closed (merged) delivery releases two items
(``release_on`` merged, and merged_or_closed) and leaves a third, on another
pull request, blocked; a pull request closed unmerged (superseded) surfaces an
item that wanted it merged, back to open with a note; the item's own pull request closed and
replaced releases it; an issue closed as a duplicate releases the item waiting
on it. The refusal of a blocked status with no why goes through the service.
Marked ``integration``: CI's integration job is the one with a PostgreSQL
service.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

import app.models  # noqa: F401 - every table, for ALL_TABLES
from app.integrations.pull_request_events import PullRequestEvent
from app.models.user import User
from app.services import work_item as wi_service
from app.services.company_managed_writes import person_writer
from app.services.work_item_pull_requests import handle_pull_request_event
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

pytestmark = pytest.mark.integration

WRITER = person_writer(is_admin=False)
REPO = "xtm-one-platform/xtm-one"


@asynccontextmanager
async def _database() -> AsyncIterator:
    async with scratch_database("blkrefs", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _member(sessions) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"member-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Member",
        hashed_password="x",
    )
    async with sessions() as db:
        db.add(user)
        await db.commit()
    await add_owner(sessions, user.id)
    return user


async def _blocked(user: User, title: str, **ref) -> dict:
    return await wi_service.create_work_item(
        user_id=str(user.id),
        title=title,
        description="the brief",
        owner_agent_id=owner_of(user.id),
        blocked_on_refs=[{"repo": REPO, **ref}],
        writer=WRITER,
    )


async def _get(user: User, item: dict) -> dict:
    return await wi_service.get_work_item(item["id"], user_id=str(user.id))


async def test_a_merged_pull_request_releases_its_items_and_only_them():
    async with _database() as sessions:
        user = await _member(sessions)
        merged = await _blocked(user, "Retest after the merge", number=200, release_on="merged")
        either = await _blocked(user, "Rebase once it lands", number=200)
        other = await _blocked(user, "Waits on another PR", number=201, release_on="merged")
        assert merged["status"] == "blocked"
        assert merged["blocked_why"] == {"text": f"Waits for: {REPO}#200 (merged)", "missing": False}

        out = await handle_pull_request_event(
            PullRequestEvent(
                kind="closed",
                repo=REPO,
                pr_numbers=(200,),
                merged=True,
                merge_sha="abc",
                closed_at="2026-11-04T00:59:04Z",
            )
        )
        assert out["released"] == {"released": 2, "noted": 0}

        for item in (merged, either):
            now = await _get(user, item)
            assert now["status"] == "open"
            assert now["claimed_by_agent_id"] is None
            assert now["blocked_on_refs"] == [] and now["blocked_why"] is None
            # The merge time GitHub states, then the release time.
            assert now["description"].startswith(f"released: {REPO}#200 merged at 2026-11-04T00:59:04Z; released at ")
            assert now["description"].endswith("the brief")
        assert (await _get(user, other))["status"] == "blocked"

        # The same delivery again moves nothing.
        again = await handle_pull_request_event(
            PullRequestEvent(kind="closed", repo=REPO, pr_numbers=(200,), merged=True)
        )
        assert again["released"] == {"released": 0, "noted": 0}


async def test_a_pull_request_closed_unmerged_surfaces_an_item_that_wanted_it_merged():
    async with _database() as sessions:
        user = await _member(sessions)
        wants_merge = await _blocked(user, "Retest after the merge", number=210, release_on="merged")
        replaced = await _blocked(user, "Own PR, closed and replaced", number=210, release_on="merged_or_closed")

        out = await handle_pull_request_event(
            PullRequestEvent(kind="closed", repo=REPO, pr_numbers=(210,), merged=False)
        )
        assert out["released"] == {"released": 1, "noted": 0, "surfaced": 1}

        surfaced = await _get(user, wants_merge)
        # Never left blocked on a wait that cannot hold: back to the owner, saying why.
        assert surfaced["status"] == "open"
        assert surfaced["claimed_by_agent_id"] is None
        assert surfaced["blocked_on_refs"] == [] and surfaced["blocked_why"] is None
        assert surfaced["description"].startswith(f"surfaced: {REPO}#210 closed, release_on merged, so it can never")
        assert surfaced["description"].endswith("the brief")
        assert surfaced["claim_notes"][-1]["text"].startswith("surfaced: ")
        assert (await _get(user, replaced))["status"] == "open"

        # The same delivery again moves nothing: the item is no longer blocked.
        again = await handle_pull_request_event(
            PullRequestEvent(kind="closed", repo=REPO, pr_numbers=(210,), merged=False)
        )
        assert again["released"] == {"released": 0, "noted": 0}


async def test_an_issue_closed_as_duplicate_releases_the_item():
    async with _database() as sessions:
        user = await _member(sessions)
        item = await _blocked(user, "Waits on the issue", kind="issue", number=220)

        out = await handle_pull_request_event(PullRequestEvent(kind="issue_closed", repo=REPO, pr_numbers=(220,)))
        assert out["released"] == {"released": 1, "noted": 0}
        now = await _get(user, item)
        assert now["status"] == "open"
        # No closing time in the event: the release time is never shown as the close time.
        assert now["description"].startswith(f"released: {REPO} issue #220 closed; released at ")


async def test_the_polling_fallback_releases_an_item_no_delivery_released(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from app.integrations import reference_state
    from app.models.work_item import WorkItem
    from app.services import work_item_blocked_refs as refs_mod

    async with _database() as sessions:
        user = await _member(sessions)
        quiet = await _blocked(user, "Merged before the note", number=230, release_on="merged")
        fresh = await _blocked(user, "Blocked a second ago", number=230, release_on="merged")
        async with sessions() as db:
            await db.execute(
                update(WorkItem)
                .where(WorkItem.id == uuid.UUID(quiet["id"]))
                .values(last_activity_at=datetime.now(UTC) - timedelta(hours=1))
            )
            await db.commit()

        reads: list = []

        async def reader(repo, kind, number, token):
            reads.append((repo, kind, number, token))
            return PullRequestEvent(
                kind="closed", repo=repo, pr_numbers=(number,), merged=True, closed_at="2026-11-04T00:59:04Z"
            )

        async def token(db, provider, user_id):
            return "tok" if str(user_id) == str(user.id) else None

        monkeypatch.setattr(reference_state, "_READERS", {"github": reader})
        monkeypatch.setattr(refs_mod, "reference_token", token)
        monkeypatch.setattr(refs_mod, "_last_polled", {})

        out = await refs_mod.poll_blocked_on_refs()
        assert out == {"read": 1, "released": 1, "noted": 0}
        assert reads == [(REPO, "pull_request", 230, "tok")]
        now = await _get(user, quiet)
        assert now["status"] == "open"
        assert now["description"].startswith(f"released: {REPO}#230 merged at 2026-11-04T00:59:04Z; released at ")
        assert (await _get(user, fresh))["status"] == "blocked"


async def test_a_blocked_status_needs_a_why_and_leaving_blocked_clears_it():
    async with _database() as sessions:
        user = await _member(sessions)
        with pytest.raises(ValueError, match="blocked_on_refs"):
            await wi_service.create_work_item(user_id=str(user.id), title="No why", status="blocked", writer=WRITER)
        item = await wi_service.create_work_item(
            user_id=str(user.id), title="Plain", owner_agent_id=owner_of(user.id), writer=WRITER
        )
        with pytest.raises(ValueError, match="blocked_reason is context, never the blocker"):
            await wi_service.update_work_item(item["id"], user_id=str(user.id), status="blocked", writer=WRITER)
        # A reason alone is no blocker (#762).
        with pytest.raises(ValueError, match="no blocker the platform releases"):
            await wi_service.update_work_item(
                item["id"], user_id=str(user.id), status="blocked", blocked_reason="the UX verdict", writer=WRITER
            )
        assert (await _get(user, item))["status"] == "open"

        blocked = await wi_service.update_work_item(
            item["id"],
            user_id=str(user.id),
            status="blocked",
            blocked_reason="the UX verdict, released by the UX Director",
            blocked_on_refs=[{"repo": REPO, "kind": "pull_request", "number": 7, "release_on": "merged"}],
            writer=WRITER,
        )
        assert blocked is not None
        why = blocked["blocked_why"]
        assert why["missing"] is False and why["text"].startswith("Waits for: ")
        assert why["text"].endswith("; the UX verdict, released by the UX Director")
        reopened = await wi_service.update_work_item(item["id"], user_id=str(user.id), status="open", writer=WRITER)
        assert reopened["blocked_reason"] is None and reopened["blocked_why"] is None


async def test_two_removals_of_one_head_wake_both_kinds_of_items_twice(monkeypatch):
    """A blocked reference and a bound pull request, through the real rows (#7031)."""
    from datetime import UTC, datetime, timedelta

    from app.integrations import reference_state
    from app.services import work_item_blocked_refs as refs_mod
    from app.services import work_item_pull_requests as wipr

    monkeypatch.setattr(reference_state, "_QUEUE_REMOVAL_DATERS", {})
    woken: list[uuid.UUID] = []

    async def dispatch(item_id, _done, _now):
        woken.append(item_id)
        return "dispatched"

    monkeypatch.setattr(wipr, "_dispatch", dispatch)

    async with _database() as sessions:
        user = await _member(sessions)
        waiting = await _blocked(user, "Waits for the merge", number=230, release_on="merged")
        bound = await wi_service.create_work_item(
            user_id=str(user.id),
            title="Owns the pull request",
            owner_agent_id=owner_of(user.id),
            payload={"pull_requests": [{"repo": REPO, "number": 230}]},
            writer=WRITER,
        )

        def removal(delivery_id: str | None, at: datetime) -> PullRequestEvent:
            stamp = at.isoformat()
            return PullRequestEvent(
                kind="dequeued",
                repo=REPO,
                pr_numbers=(230,),
                head_sha="a" * 40,
                conclusion="failed_checks",
                closed_at=stamp,
                received_at=stamp if delivery_id else None,
                delivery_id=delivery_id,
            )

        async def park_again() -> None:
            # Its references are kept with what they recorded.
            await wi_service.update_work_item(waiting["id"], user_id=str(user.id), status="blocked", writer=WRITER)

        first = datetime.now(UTC)
        for n, delivery_id in enumerate(("d-1", "d-2"), start=1):
            # The same time on both removals: the delivery tells them apart.
            out = await handle_pull_request_event(removal(delivery_id, first))
            assert out["released"] == {"surfaced": 1, "noted": 0}
            assert (await _get(user, waiting))["status"] == "open"
            assert woken == [uuid.UUID(bound["id"])] * n
            await park_again()
            again = await handle_pull_request_event(removal(delivery_id, first + timedelta(minutes=5)))
            assert again["released"] == {"surfaced": 0, "noted": 0}
            assert len(woken) == n

        # The poll reads the removal the webhook reported: no second wake.
        read = removal(None, first - timedelta(seconds=2))
        item_id = uuid.UUID(waiting["id"])
        assert await refs_mod._apply_dequeue_to_item(item_id, read, datetime.now(UTC), polled=True) is None
        assert (await _get(user, waiting))["status"] == "blocked"


async def test_a_removal_no_delivery_reported_wakes_the_bound_item_a_note_was_written_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The time of the block is kept through a later note, and the poll tells the removal once (#7063)."""
    from datetime import UTC, datetime, timedelta

    from app.integrations import reference_state
    from app.models.work_item import WorkItem
    from app.services import work_item_blocked_refs as refs_mod
    from app.services import work_item_pull_requests as wipr

    head = "a" * 40
    woken: list[str] = []

    async def dispatch(_item_id: object, done: wipr.CiCompleted, _now: object) -> str:
        woken.append(done.conclusion)
        return "not dispatched: no work_item inbox of its owner takes it"

    async def ci(_repo: str, _number: int, _token: str) -> dict[str, object]:
        return {"head_sha": head, "draft": False, "conclusion": "success"}

    async def token(_db: object, _provider: str, _user_id: object) -> str:
        return "tok"

    async with _database() as sessions:
        user = await _member(sessions)
        verdict = {"head_sha": head, "dispatched": [f"{head}:success:workflow:1"]}
        bound = await wi_service.create_work_item(
            user_id=str(user.id),
            title="Owns the pull request",
            owner_agent_id=owner_of(user.id),
            payload={"pull_requests": [{"repo": REPO, "number": 231, "head_sha": head, "ci": verdict}]},
            writer=WRITER,
        )
        item_id = uuid.UUID(bound["id"])

        async def row() -> WorkItem:
            async with sessions() as db:
                found: WorkItem = await db.get(WorkItem, item_id)
                return found

        assert (await row()).blocked_at is None
        await wi_service.update_work_item(
            bound["id"], user_id=str(user.id), status="blocked", blocked_reason="waits for its merge", writer=WRITER
        )
        blocked = (await row()).blocked_at
        assert blocked is not None
        removed_at = datetime.now(UTC)
        await wi_service.update_work_item(bound["id"], user_id=str(user.id), note="still queued", writer=WRITER)
        noted = await row()
        assert noted.blocked_at == blocked and noted.last_activity_at > removed_at

        async def removal(repo: str, number: int, _token: str) -> PullRequestEvent:
            return PullRequestEvent(
                kind="dequeued",
                repo=repo,
                pr_numbers=(number,),
                head_sha=head,
                conclusion="failed_checks",
                closed_at=removed_at.isoformat(),
            )

        monkeypatch.setattr(wipr, "_dispatch", dispatch)
        monkeypatch.setattr(refs_mod, "reference_token", token)
        monkeypatch.setattr(reference_state, "_PULL_REQUEST_CI_READERS", {"github": ci})
        monkeypatch.setattr(reference_state, "_QUEUE_REMOVAL_READERS", {"github": removal})
        for minutes in (5, 15):
            monkeypatch.setattr(wipr, "_ci_polled", {})
            await wipr.poll_pull_request_ci(datetime.now(UTC) + timedelta(minutes=minutes))
            assert woken == ["dequeued"]

        await wi_service.update_work_item(bound["id"], user_id=str(user.id), status="open", writer=WRITER)
        assert (await row()).blocked_at is None
