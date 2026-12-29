# SPDX-License-Identifier: Apache-2.0
"""#6564: a relink to a GitHub ticket is read on the GitHub behaviour of its repository, whatever the default is.

- The ticket is linked under that behaviour and pinned, the default Jira adapter is never called, and the approved
  steps go on it in one comment. A plain sync and the scheduled pass follow it there, a day later too.
- The ticket the case held on another behaviour is followed status-only: nothing is written on it.
- No GitHub behaviour of that repository: ``not_connected``, no provider called, the case keeps its ticket.
- A Jira key is read on the default behaviour, as before.
- The routed sync names a ticket recorded by hand that no routed behaviour takes.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_publish
from app.services.ctem.core import case_tickets
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticket_sync
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.organization import profile as oc
from tests.test_ctem_ticket_ownership_6448 import (  # noqa: F401
    BASE,
    HAND,
    NOW,
    STEPS,
    Session,
    _case,
    _no_reads,
)
from tests.test_ctem_ticketing import _SyncSession

REPO = "acme/app"
ISSUE = f"{REPO}#7"
PLATFORM = tb.Behavior(
    id="platform",
    row_id=uuid.UUID(int=2),
    name="Platform",
    is_default=False,
    owner_group="g-platform",
    integration="gh",
    repository=REPO,
)
DEFAULT = tb.Behavior(
    id=tb.DEFAULT_ID, row_id=uuid.UUID(int=1), name="Default", is_default=True, integration="jira", project="ITS"
)


class Tracker:
    """A ticketing system holding several tickets; every call it gets is kept."""

    def __init__(self, provider: str, *keys: str, repository: str = "") -> None:
        self.provider, self.repository = provider, repository
        self.status = dict.fromkeys(keys, "open")
        self.bodies = dict.fromkeys(keys, HAND)
        self.calls: list[tuple[str, str]] = []
        self.comments: list[str] = []

    def _known(self, call: str, key: str) -> str:
        self.calls.append((call, key))
        found = next((k for k in self.status if k.casefold() == key.casefold()), "")
        if not found:
            raise tk.TicketingError(f"{self.provider} has no {key}")
        return found

    async def read_status(self, key: str) -> tk.RemoteTicket:
        found = self._known("read", key)
        return tk.RemoteTicket(key=found, url=f"https://t/{found}", status=self.status[found])

    async def read_body(self, key: str) -> ownership.RemoteBody:
        return ownership.RemoteBody(self.bodies[self._known("body", key)], False)

    async def comment(self, key: str, text: str) -> None:
        self._known("comment", key)
        self.comments.append(text)

    async def update(self, key: str, draft: tk.TicketDraft, *, status: str | None = None) -> tk.RemoteTicket:
        self._known("update", key)
        return await self.read_status(key)

    async def rewrite_body(self, key: str, draft: tk.TicketDraft) -> None:
        self._known("rewrite", key)


class World:
    """An organization with its Default on Jira and a team on the GitHub repository ``acme/app``."""

    def __init__(self) -> None:
        self.jira = Tracker("jira", "ITS-1", "ITS-9")
        self.github = Tracker("github", ISSUE, repository=REPO)
        self.behaviors = tb.TicketBehaviors(default_behavior=DEFAULT, teams=(PLATFORM,))
        self.jira_connected = True

    async def sync(self, case: CtemCase, *, minutes: float = 0, **asked: Any) -> dict[str, Any]:
        db = cast(AsyncSession, Session(case))
        return await tk.sync_one(db, case, base_url=BASE, now=NOW + timedelta(minutes=minutes), **asked)

    async def scheduled(self, case: CtemCase, *, minutes: float) -> None:
        db = cast(AsyncSession, _SyncSession([case]))
        await ticket_sync.sync_cases(db, base_url=BASE, now=NOW + timedelta(minutes=minutes))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()

    async def _version(_db: Any) -> Any:
        return SimpleNamespace(organization_id=_case().organization_id)

    async def _load(*_a: Any) -> tb.TicketBehaviors:
        return world.behaviors

    async def _adapter(_db: Any, *, target: Any, repository: str = "") -> Any:
        if target.integration == "gh":
            return world.github
        return world.jira if world.jira_connected else tk.NO_CREDENTIAL

    async def _facts(*_a: Any, **_k: Any) -> list[tt.AssetFacts]:
        # Owned by no team: routing sends the case to the Default, on Jira.
        return [tt.AssetFacts("web-1")]

    monkeypatch.setattr(oc, "current_version", _version)
    monkeypatch.setattr(tb, "load", _load)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    monkeypatch.setattr(tt, "case_asset_facts", _facts)
    return world


def _jira_ticket(key: str = "ITS-1", **sync: Any) -> dict[str, Any]:
    record = {"state": "in_sync", "since": NOW.isoformat(), "provider": "jira", "correlation": "xtm-ctem-x", **sync}
    return {"integration": "jira", "key": key, "url": "u", "status": "open", "at": NOW.isoformat(), "sync": record}


def _recorded(key: str, integration: str = "github") -> dict[str, Any]:
    return {"integration": integration, "key": key, "url": None, "status": "open", "at": NOW.isoformat()}


def _ticket(case: CtemCase, key: str) -> dict[str, Any]:
    return next(t for t in case.tickets if t["key"] == key)


@pytest.mark.asyncio
@pytest.mark.parametrize("jira_connected", [True, False])
@pytest.mark.parametrize("asked", [ISSUE, "Acme/App#7"])
async def test_a_github_key_links_on_its_behaviour_and_gets_the_steps(
    world: World, asked: str, jira_connected: bool
) -> None:
    world.jira_connected = jira_connected
    case = _case()
    answer = await world.sync(case, relink_key=asked, rewrite_with=STEPS)
    assert answer["connected"] is True and answer["action"] == "relinked" and not answer["error"]
    assert answer["ticket"]["key"] == ISSUE and answer["ticket"]["integration"] == "gh"
    sync = answer["ticket"]["sync"]
    assert sync["target"] == "platform" and sync["pinned"] is True
    assert sync["correlation"] == tt.correlation_for(tk.correlation_of(case), "platform")
    # The steps are one comment, the description a person wrote is left alone, Jira hears nothing.
    assert answer["steps_commented"] is True and len(world.github.comments) == 1
    assert "1. Take a backup" in world.github.comments[0]
    # #6871: whose it is comes from the records alone, its marks are not even read.
    assert {call for call, _ in world.github.calls} == {"read", "comment"}
    assert world.jira.calls == []
    # Asked again, in either writing: already linked, the plan is not said twice.
    again = await world.sync(case, relink_key=asked, rewrite_with=STEPS, minutes=1)
    assert again["code"] == "already_linked" and len(world.github.comments) == 1
    assert [t["key"] for t in case.tickets] == [ISSUE]


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
async def test_the_linked_ticket_is_followed_at_once_and_a_day_later(world: World, held: bool) -> None:
    case = _case(tickets=[_jira_ticket()] if held else [])
    await world.sync(case, relink_key=ISSUE)
    for minutes in (1, 26 * 60):
        before = len(world.github.calls)
        answer = await world.sync(case, minutes=minutes)
        assert answer["action"] == "pulled" and [t["key"] for t in answer["tickets"]] == [ISSUE]
        assert len(world.github.calls) > before
    world.github.status[ISSUE] = "in_progress"
    await world.scheduled(case, minutes=52 * 60)
    ticket = _ticket(case, ISSUE)
    assert ticket["status"] == "in_progress" and not case_tickets.is_retired(ticket)
    assert ticket["sync"]["target"] == "platform" and ticket["sync"]["pinned"] is True
    assert world.github.comments == []


@pytest.mark.asyncio
async def test_a_live_jira_ticket_is_followed_status_only(world: World) -> None:
    case = _case(tickets=[_jira_ticket()])
    answer = await world.sync(case, relink_key=ISSUE)
    assert "ITS-1 stays followed: its status still reaches the case" in answer["notes"]
    assert world.jira.calls == []
    assert [t["key"] for t in tk.managed_tickets(case)] == [ISSUE]
    assert [t["key"] for t in tk.followed_tickets(case)] == ["ITS-1"]
    world.jira.status["ITS-1"] = "in_progress"
    await world.sync(case, minutes=1)
    assert _ticket(case, "ITS-1")["status"] == "in_progress"
    # A day later it is not closed as moved, and the case's closure is said on the GitHub ticket alone.
    await world.scheduled(case, minutes=26 * 60)
    case.state = "resolved"
    await world.sync(case, minutes=27 * 60)
    assert not case_tickets.is_retired(_ticket(case, "ITS-1"))
    assert {call for call, _ in world.jira.calls} == {"read"}
    assert len(world.github.comments) == 1


@pytest.mark.asyncio
async def test_a_replaced_jira_ticket_is_retired(world: World) -> None:
    case = _case(tickets=[_jira_ticket()])
    answer = await world.sync(case, relink_key=ISSUE, replace=True)
    assert "ITS-1 is retired: it was gone or replaced" in answer["notes"]
    assert case_tickets.is_retired(_ticket(case, "ITS-1")) and tk.followed_tickets(case) == []
    assert answer["ticket"]["sync"]["relinked_from"] == "ITS-1"


@pytest.mark.asyncio
async def test_a_ticket_linked_again_is_the_newest_one(world: World) -> None:
    """The GitHub entry keeps its older place when written in place: the case still reads it as its ticket."""
    case = _case()
    await world.sync(case, relink_key=ISSUE)
    await world.sync(case, detach=True, minutes=1)
    case.tickets = [*case.tickets, _jira_ticket()]
    answer = await world.sync(case, relink_key=ISSUE, rewrite_with=STEPS, minutes=2)
    assert answer["action"] == "relinked" and answer["ticket"]["key"] == ISSUE
    assert answer["steps_commented"] is True


@pytest.mark.asyncio
async def test_a_hand_recorded_issue_is_linked_once(world: World) -> None:
    case = _case(tickets=[_recorded(ISSUE)])
    await world.sync(case, relink_key=ISSUE)
    assert [(t["integration"], t["key"]) for t in case.tickets] == [("gh", ISSUE)]
    assert not any("kept as a reference" in note for note in (await world.sync(case, minutes=1))["notes"])


@pytest.mark.asyncio
@pytest.mark.parametrize("teams", [(), (PLATFORM,)])
async def test_no_behaviour_of_the_repository_changes_nothing(world: World, teams: tuple[tb.Behavior, ...]) -> None:
    world.behaviors = tb.TicketBehaviors(default_behavior=DEFAULT, teams=teams)
    before = [_jira_ticket()]
    case = _case(tickets=[dict(t) for t in before])
    answer = await world.sync(case, relink_key="acme/other#3", rewrite_with=STEPS)
    assert answer["code"] == "not_connected" and answer["action"] == "none" and not answer["error"]
    assert "acme/other#3" in answer["notes"][0] and "GitHub" in answer["notes"][0]
    assert answer["steps_commented"] is False
    assert case.tickets == before and world.jira.calls == [] and world.github.calls == []


@pytest.mark.asyncio
async def test_a_jira_key_is_read_on_the_default_behaviour(world: World) -> None:
    case = _case(tickets=[_jira_ticket()])
    answer = await world.sync(case, relink_key="ITS-9", rewrite_with=STEPS)
    assert answer["action"] == "relinked" and answer["ticket"]["integration"] == "jira"
    assert "target" not in answer["ticket"]["sync"] and "pinned" not in answer["ticket"]["sync"]
    assert answer["ticket"]["sync"]["correlation"] == "xtm-ctem-x"
    assert answer["steps_commented"] is True and world.github.calls == []


@pytest.mark.asyncio
async def test_a_key_the_tracker_writes_otherwise_still_gets_the_steps(world: World) -> None:
    answer = await world.sync(_case(), relink_key="its-9", rewrite_with=STEPS)
    assert answer["ticket"]["key"] == "ITS-9" and answer["steps_commented"] is True


@pytest.mark.asyncio
async def test_a_recorded_ticket_no_routed_behaviour_takes_is_named(world: World) -> None:
    case = _case(tickets=[_recorded(ISSUE)])
    answer = await world.sync(case)
    assert any(f"github:{ISSUE}" in note and "not synced" in note for note in answer["notes"])
    assert answer["tickets"] == [] and world.github.calls == []


@pytest.fixture
def relink_page(monkeypatch: pytest.MonkeyPatch) -> Callable[[CtemCase, str], Any]:
    """The relink route of the case page, its access checks and its reads faked."""

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def _relink(case: CtemCase, key: str) -> Any:
        async def _visible(*_a: Any, **_k: Any) -> Any:
            return (case, [], None), {"tickets": case.tickets}

        monkeypatch.setattr(api, "visible_case", _visible)
        db = Session(case)
        monkeypatch.setattr(db, "commit", _nothing, raising=False)
        user = SimpleNamespace(id=uuid.UUID(int=9), ctem_vertical=None, is_admin=True)
        body = api.CaseTicketRelink(key=key)
        return await api.relink_ctem_case_ticket(case.id, body, cast(Any, db), cast(Any, user))

    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(api, "require_acts_on", _nothing)
    monkeypatch.setattr(api, "demo_hidden_from", lambda *_a: False)
    monkeypatch.setattr(case_publish, "publish_pending", _nothing)
    return _relink


@pytest.mark.asyncio
async def test_the_case_page_links_the_github_ticket_too(
    world: World, relink_page: Callable[[CtemCase, str], Any]
) -> None:
    case = _case(tickets=[_jira_ticket()])
    shown = await relink_page(case, ISSUE)
    linked = shown["tickets"][-1]
    assert linked["key"] == ISSUE and linked["integration"] == "gh" and linked["sync"]["target"] == "platform"
    assert world.jira.calls == [] and case_tickets.is_retired(_ticket(case, "ITS-1"))
    with pytest.raises(HTTPException) as refused:
        await relink_page(case, "acme/other#3")
    assert cast(Any, refused.value.detail)["code"] == "not_connected"
