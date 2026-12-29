# SPDX-License-Identifier: Apache-2.0
"""#6871, on PostgreSQL: the labels per case of earlier releases are taken off the tickets, with nothing lost.

- A record that does not say who opened its ticket is settled, and saved, before the label that tells it goes.
- Only the names this platform gave go. A person's label, or another platform's, stays.
- Nothing is written while another build may still run, and a pass that stops half way goes on from there.

The two real adapters run on a tracker held in memory (``tests/test_ctem_ticket_reference_6871.py``).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.platform_build import PlatformBuild
from app.services import platform_builds as pb
from app.services.ctem.ticketing import case_cleanup, ticket_sync
from app.services.ctem.ticketing import label_cleanup as lc
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing.ticket_behaviors import DEFAULT_ID, Behavior, TicketBehaviors
from app.services.ctem.ticketing.ticket_contract import TicketingError
from app.services.ctem.ticketing.ticketing_targets import correlation_for
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_ticket_ownership_6448 import NOW, _case
from tests.test_ctem_ticket_reference_6871 import GitHub, Jira

pytestmark = pytest.mark.integration

ORG = uuid.UUID(int=1)
CHANGED_AT = datetime(2026, 12, 1, tzinfo=UTC)
#: The label of a case of another platform, and one a person wrote.
FOREIGN, PERSONAL = "xtm-ctem-00112233445566ff", "xtm-ctem-review"


class Labels(GitHub):
    """The GitHub tracker, with its list of labels."""

    def __init__(self) -> None:
        super().__init__()
        self.defined: set[str] = set()
        self.writes: list[str] = []
        self.no_permission = False

    async def _call(self, method: str, path: str, action: str, **kwargs: Any) -> Any:
        if method != "get":
            self.writes.append(f"{method} {path}")
        if method == "delete" and "/issues/" not in path:
            if self.no_permission:
                raise TicketingError("HTTP 403", refused=True)
            name = unquote(path.rsplit("/", 1)[1])
            if name not in self.defined:
                raise TicketingError("HTTP 404", fix_code="fix_ticketing_project", refused=True)
            self.defined.remove(name)
            return {}
        if method == "delete":
            number, name = int(path.split("/")[4]), unquote(path.rsplit("/", 1)[1])
            self.store.held[number]["labels"].remove(name)
            return {}
        if method == "get" and path.endswith("/issues"):
            kwargs["params"] = {"page": 1, **kwargs["params"]}
        return await super()._call(method, path, action, **kwargs)


class JiraLabels(Jira):
    def __init__(self) -> None:
        super().__init__()
        self.defined: set[str] = set()
        self.writes: list[str] = []

    async def _call(self, method: str, path: str, action: str, **kwargs: Any) -> Any:
        if method != "get":
            self.writes.append(f"{method} {path}")
        for change in (kwargs.get("json") or {}).get("update", {}).get("labels", []):
            if "remove" in change:
                self.store.held[int(path.split("-")[1])]["labels"].remove(change["remove"])
        return await super()._call(method, path, action, **kwargs)


@pytest.fixture(params=[Labels, JiraLabels], ids=["github", "jira"])
def tracker(request: pytest.FixtureRequest) -> Any:
    return request.param()


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    state = {"alone": True}

    async def _runs_alone(_db: Any) -> bool:
        return state["alone"]

    monkeypatch.setattr(pb, "runs_alone", _runs_alone)
    return state


@asynccontextmanager
async def _database(*cases: CtemCase) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemlabels", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            session.add(Organization(id=ORG, name="Acme", role="primary"))
            await session.flush()
            for case in cases:
                case.updated_at = CHANGED_AT
                session.add(case)
            await session.commit()
        yield db.sessions


def _behaviors() -> TicketBehaviors:
    def _behavior(name: str, default: bool) -> Behavior:
        return Behavior(id=name, row_id=None, name=name, is_default=default, integration="i", project="ITS")

    return TicketBehaviors(default_behavior=_behavior(DEFAULT_ID, True), teams=(_behavior("infra", False),))


async def _pass(sessions: Any, monkeypatch: pytest.MonkeyPatch, tracker: Any, now: datetime = NOW) -> lc.LabelCleanup:
    """One pass over every case, as :func:`ticket_sync.sync_cases` walks them."""

    async def _adapter(_db: Any, *, target: Any = None, repository: str = "") -> Any:
        return tracker

    monkeypatch.setattr(tk, "adapter_for", _adapter)
    cleanup = lc.LabelCleanup()
    async with sessions() as session:
        for case in (await session.scalars(select(CtemCase).order_by(CtemCase.id))).all():
            await case_cleanup.clean_case(session, case, _behaviors(), {}, cleanup, now=now)
    return cleanup


def _ticket(key: str, *, target: str = "", **sync: Any) -> dict[str, Any]:
    return {
        "integration": "i",
        "key": key,
        "status": "open",
        "sync": {"state": "in_sync", "since": NOW.isoformat(), **({"target": target} if target else {}), **sync},
    }


def _own(case: CtemCase, target: str = "") -> str:
    return correlation_for(tk.correlation_of(case), target or DEFAULT_ID)


def _body(reference: str) -> str:
    return f"**Why**\nText\n\n---\n{tk.reference_line(reference)}"


async def _sync_of(sessions: Any, case: CtemCase) -> dict[str, Any]:
    async with sessions() as session:
        row = await session.get(CtemCase, case.id)
        assert row is not None and row.updated_at == CHANGED_AT, "the case did not change for its reader"
        return dict(row.tickets[-1]["sync"])


@pytest.mark.parametrize("target", ["", "infra"], ids=["single", "team"])
@pytest.mark.parametrize("state", ["remediating", "resolved"])
async def test_a_record_without_origin_keeps_created_and_every_other_label_stays(
    tracker: Any, target: str, state: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=lc.__name__)
    case = _case(state=state)
    own = _own(case, target)
    labels = ["security", PERSONAL, FOREIGN, own]
    number = tracker.store.write("T", _body(own), labels, state="open" if state == "remediating" else "closed")
    tracker.defined = {*labels}
    case.tickets = [_ticket(tracker.key(number), target=target, correlation=own)]
    async with _database(case) as sessions:
        assert (await _pass(sessions, monkeypatch, tracker)).done == 1
        assert tracker.store.held[number]["labels"] == ["security", PERSONAL, FOREIGN, "xtm-ctem"]
        sync = await _sync_of(sessions, case)
        assert sync["origin"] == ownership.CREATED and sync["labels_checked"] == lc.CHECKED
        assert "labels_going" not in sync
        assert [r.getMessage() for r in caplog.records if "removed" in r.getMessage()] == [
            f"CTEM ticket {tracker.key(number)}: labels per case removed: {own}"
        ]
        if isinstance(tracker, Labels):
            assert tracker.defined == {"security", PERSONAL, FOREIGN}
        assert not any("comment" in write for write in tracker.writes)
        tracker.writes.clear()
        assert (await _pass(sessions, monkeypatch, tracker)).done == 0 and tracker.writes == []


async def test_the_origin_is_saved_before_the_label_goes_and_a_stopped_pass_resumes(
    tracker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case()
    own = _own(case)
    number = tracker.store.write("T", _body(own), ["xtm-ctem", own])
    tracker.defined = {"xtm-ctem", own}
    case.tickets = [_ticket(tracker.key(number), correlation=own)]
    release = tracker.release_marks

    async def _killed(key: str, left: Any, reference: str) -> None:
        await release(key, left, reference)
        raise RuntimeError("the worker stopped")

    async with _database(case) as sessions:
        monkeypatch.setattr(tracker, "release_marks", _killed)
        with pytest.raises(RuntimeError):
            await _pass(sessions, monkeypatch, tracker)
        assert tracker.store.held[number]["labels"] == ["xtm-ctem"]
        sync = await _sync_of(sessions, case)
        assert sync["origin"] == ownership.CREATED and "labels_checked" not in sync
        monkeypatch.setattr(tracker, "release_marks", release)
        assert (await _pass(sessions, monkeypatch, tracker)).done == 1
        sync = await _sync_of(sessions, case)
        assert sync["origin"] == ownership.CREATED and sync["labels_checked"] == lc.CHECKED
        if isinstance(tracker, Labels):
            assert tracker.defined == {"xtm-ctem"}


async def test_nothing_is_written_while_another_build_runs(
    tracker: Any, _alone: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case()
    number = tracker.store.write("T", _body(_own(case)), [_own(case)])
    case.tickets = [_ticket(tracker.key(number), correlation=_own(case))]
    _alone["alone"] = False
    async with _database(case) as sessions:
        assert (await _pass(sessions, monkeypatch, tracker)).done == 0
        assert tracker.writes == [] and "origin" not in await _sync_of(sessions, case)


async def test_a_shared_ticket_loses_the_label_of_every_case_that_followed_it(
    tracker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cases that follow it, one that left it, one whose record is gone and one merged away since."""
    first, second, left, lost, merged = (_case(f"Case {n}") for n in range(5))
    behavior_gone = correlation_for(_own(left), "old-team")
    labels = [_own(first), _own(second, "infra"), behavior_gone, _own(lost), _own(merged), PERSONAL]
    number = tracker.store.write("T", _body(_own(first)), labels)
    key = tracker.key(number)
    first.tickets = [_ticket(key, correlation=_own(first), origin=ownership.CREATED)]
    second.tickets = [_ticket(key, correlation=_own(first))]
    left.tickets = [_ticket(key, target="old-team", detached_at=NOW.isoformat(), retired_at=NOW.isoformat())]
    async with _database(first, second, left, lost) as sessions:
        async with sessions() as session:
            session.add(
                CtemCaseEvent(case_id=first.id, actor="system", kind="merge", from_value=str(merged.id), at=NOW)
            )
            await session.commit()
        assert (await _pass(sessions, monkeypatch, tracker)).done == 1
        assert tracker.store.held[number]["labels"] == [PERSONAL, "xtm-ctem"]
        for case in (first, second, left):
            sync = await _sync_of(sessions, case)
            assert sync["origin"] == ownership.CREATED and sync["labels_checked"] == lc.CHECKED


async def test_a_persons_ticket_gets_the_fixed_label_and_a_detached_one_does_not(
    tracker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked, detached = _case("Linked"), _case("Detached")
    one = tracker.store.write("T", "By hand", ["theirs", _own(linked)])
    two = tracker.store.write("U", "By hand", ["theirs", _own(detached)])
    linked.tickets = [_ticket(tracker.key(one), origin=ownership.LINKED)]
    detached.tickets = [_ticket(tracker.key(two), detached_at=NOW.isoformat(), retired_at=NOW.isoformat())]
    async with _database(linked, detached) as sessions:
        await _pass(sessions, monkeypatch, tracker)
        assert tracker.store.held[one]["labels"] == ["theirs", "xtm-ctem"]
        assert tracker.store.held[two]["labels"] == ["theirs"]
        # The label alone never proved that the sync opened the ticket.
        assert (await _sync_of(sessions, detached))["origin"] == ownership.LINKED


async def test_a_ticket_that_refuses_the_change_is_left_and_one_not_reached_is_asked_again(
    tracker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case()
    number = tracker.store.write("T", _body(_own(case)), ["xtm-ctem", _own(case)], state="closed")
    case.tickets = [_ticket(tracker.key(number), correlation=_own(case))]
    asked = 0

    def _fails(refused: bool) -> Callable[..., Any]:
        async def _call(*_args: Any) -> None:
            nonlocal asked
            asked += 1
            raise TicketingError("no", refused=refused)

        return _call

    read = tracker.read_labels
    async with _database(case) as sessions:
        now = NOW
        # Unreachable, whatever the answer says: never given up, each time later.
        monkeypatch.setattr(tracker, "read_labels", _fails(True))
        for _ in range(lc.MAX_REFUSALS + 2):
            await _pass(sessions, monkeypatch, tracker, now)
            await _pass(sessions, monkeypatch, tracker, now + timedelta(minutes=4))
            now += lc.RETRY_MAX
        assert asked == lc.MAX_REFUSALS + 2 and "labels_checked" not in await _sync_of(sessions, case)
        # Reached, and the ticket refuses the change.
        monkeypatch.setattr(tracker, "read_labels", read)
        monkeypatch.setattr(tracker, "release_marks", _fails(True))
        asked = 0
        for _ in range(lc.MAX_REFUSALS + 2):
            await _pass(sessions, monkeypatch, tracker, now)
            now += lc.RETRY_MAX
        assert asked == lc.MAX_REFUSALS
        sync = await _sync_of(sessions, case)
        assert sync["labels_checked"] == lc.CHECKED and sync["origin"] == ownership.CREATED


async def test_a_label_another_issue_carries_keeps_its_definition(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    used, free = _case("Used"), _case("Free")
    github = Labels()
    for case in (used, free):
        number = github.store.write("T", _body(_own(case)), ["xtm-ctem", _own(case)])
        case.tickets = [_ticket(github.key(number), correlation=_own(case), origin=ownership.CREATED)]
    github.store.write("A person's", "", [_own(used)])
    github.defined = {_own(used), _own(free)}
    github.no_permission = True
    async with _database(used, free) as sessions:
        assert (await _pass(sessions, monkeypatch, github)).done == 2, "the tickets are clean all the same"
        assert github.defined == {_own(used), _own(free)}
        assert sum("definitions stay" in r.getMessage() for r in caplog.records) == 1
        github.no_permission = False
        await github.drop_labels(github.key(2), [_own(used), _own(free)])
        assert github.defined == {_own(used)}


async def test_the_scheduled_sync_cleans_a_few_tickets_a_pass_and_moves_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.ctem.ticketing import ticket_behaviors as tb

    github = Labels()
    cases = [_case(f"Case {n}", state="resolved") for n in range(lc.TICKETS_PER_PASS + 2)]
    for case in cases:
        number = github.store.write("T", _body(_own(case)), [_own(case)], state="closed")
        case.tickets = [{**_ticket(github.key(number), correlation=_own(case)), "status": "done"}]

    async def _current(_db: Any, organization_id: Any = None) -> Any:
        return type("V", (), {"organization_id": ORG})()

    async def _load(_db: Any, _org: Any) -> TicketBehaviors:
        return TicketBehaviors(default_behavior=_behaviors().default_behavior)

    async def _adapter(_db: Any, *, target: Any = None, repository: str = "") -> Any:
        return github

    async def _nothing(*_args: Any) -> None:
        return None

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tb, "load", _load)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    for name in ("read_sync_cursor", "write_sync_cursor", "read_sync_lap", "write_sync_lap"):
        monkeypatch.setattr(tk, name, _nothing)
    async with _database(*cases) as sessions:
        for cleaned in (lc.TICKETS_PER_PASS, 2, 0):
            async with sessions() as session:
                counts = await ticket_sync.sync_cases(session, now=NOW, commit_each=True)
            assert counts.get("labels_checked", 0) == cleaned and counts["errors"] == 0
            assert counts["retest"] == counts["created"] == 0
        assert all(held["labels"] == ["xtm-ctem"] for held in github.store.held.values())
        async with sessions() as session:
            rows = (await session.scalars(select(CtemCase))).all()
            assert {row.state for row in rows} == {"resolved"}
            # The pulls of these passes kept what the clean-up wrote.
            assert {row.tickets[0]["sync"]["labels_checked"] for row in rows} == {lc.CHECKED}
            assert (await session.scalars(select(CtemCaseEvent))).all() == []


async def test_a_build_runs_alone_once_no_other_was_seen_for_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(settings, "app_version", "3.0.0")
    monkeypatch.setattr(settings, "git_sha", "bbbbbbb2")
    now, tick = datetime.now(UTC), timedelta(seconds=1)

    def _build(sha: str, first: timedelta, last: timedelta) -> PlatformBuild:
        return PlatformBuild(version="3.0.0", git_sha=sha, first_seen_at=now - first, last_seen_at=now - last)

    async with _database() as sessions, sessions() as session:
        assert not await pb.runs_alone(session, now=now), "no row names this build yet"
        session.add(_build("bbbbbbb2", pb.DRAIN_GRACE - tick, tick))
        await session.flush()
        assert not await pb.runs_alone(session, now=now), "it just booted"
        session.add(_build("aaaaaaa1", timedelta(days=3), pb.DRAIN_GRACE - 3 * tick))
        await session.flush()
        assert not await pb.runs_alone(session, now=now + tick), "an older build still answers"
        now += 2 * tick
        assert await pb.runs_alone(session, now=now + tick)
        session.add(_build("ccccccc3", tick, tick))
        await session.flush()
        assert not await pb.runs_alone(session, now=now + tick), "a newer build boots"
