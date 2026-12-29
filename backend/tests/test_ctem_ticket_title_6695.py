# SPDX-License-Identifier: Apache-2.0
"""#6695: the open ticket of a renamed case takes its title.

- The title is written, once (the description follows it since #6865), on the three trackers, on the single-target and the per-team sync.
- Every writer of the title records it, so the sync after it writes nothing.
- A refused title is an error on every case of the ticket until it is written.
- A title a person wrote stays until the case is renamed, and the case says so.
- A ticket written elsewhere, or a closed one, is never renamed.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any, cast

import pytest

from app.integrations.providers.github import ticketing as gh_tk
from app.integrations.providers.jira import ticketing as jira_tk
from app.integrations.providers.servicenow import ticketing as sn_tk
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticket_state
from app.services.ctem.ticketing import ticketing as tk
from app.services.organization.profile import TicketingSync
from tests.test_ctem_ticket_leave_shared_6692 import (  # noqa: F401 (world is a fixture)
    BASE,
    BEHAVIORS,
    NOW,
    SHARED,
    SYNC,
    Tracker,
    World,
    _record,
    _share,
    world,
)

NEW = "Restore the sensor on 35 devices"


class Titled(Tracker):
    """The tracker with a title in its answers, a title-only write, and every write of a title kept."""

    def __init__(self, prefix: str, provider: str = "jira") -> None:
        super().__init__(prefix)
        self.provider = provider
        self.writes: list[str] = []
        self.alone: list[str] = []
        self.refuse_title = False

    def _remote(self, key: str) -> tk.RemoteTicket:
        return replace(super()._remote(key), title=self.issues[key].title)

    async def create(self, draft: tk.TicketDraft) -> tk.RemoteTicket:
        self.writes.append(draft.title)
        return await super().create(draft)

    async def update(self, key: str, draft: tk.TicketDraft, *, status: str | None = None) -> tk.RemoteTicket:
        self.writes.append(draft.title)
        return await super().update(key, draft, status=status)

    async def rewrite_title(self, key: str, title: str) -> None:
        if self.refuse_title:
            raise tk.TicketingError("the summary cannot be edited", fix="edit it", fix_code="fix_ticketing_field")
        self.writes.append(title)
        self.alone.append(title)
        self.issues[key].title = title


@pytest.fixture
def its(world: World) -> Titled:  # noqa: F811
    world.its, world.infra = Titled("ITS"), Titled("INFRA")
    return world.its


async def _open(world: World, sync: Any = SYNC) -> Any:  # noqa: F811
    a = world.cases[0]
    await tk.ensure_ticket(world.db, a, cast(Any, world.its), sync, integration="int-default", base_url=BASE, now=NOW)
    return a


def _forget(*cases: Any) -> None:
    """The records as they were before #6695: no title."""
    for case in cases:
        case.tickets = [
            {**t, "sync": {k: v for k, v in t["sync"].items() if k != "title_written"}} for t in case.tickets
        ]


async def _quiet(world: World, tracker: Titled, *cases: Any) -> None:  # noqa: F811
    """One more sync of each case writes no title."""
    before = list(tracker.writes)
    for case in cases:
        assert not (await world.pull(case)).error
    assert tracker.writes == before


@pytest.mark.asyncio
async def test_a_renamed_case_renames_its_ticket_once_and_its_title_line(world: World, its: Titled) -> None:  # noqa: F811
    a = await _open(world)
    body, labels = world.issue.body.replace(a.title, NEW), list(world.issue.labels)
    a.title = NEW
    outcome = await world.pull(a)
    assert world.issue.title == NEW and its.alone == [NEW] and NEW in body
    assert "the ticket's title was updated to the title of the case" in outcome.notes
    assert (world.issue.body, world.issue.labels, world.issue.comments, world.issue.status) == (
        body,
        labels,
        [],
        "open",
    )
    a.title = "  Restore the  sensor on 35 devices "
    await _quiet(world, its, a)


@pytest.mark.asyncio
async def test_the_per_team_sync_renames_the_ticket_too(world: World, its: Titled) -> None:  # noqa: F811
    a = await _open(world)
    a.title = NEW
    outcome = await tk.sync_case_routed(world.db, a, BEHAVIORS, base_url=BASE, now=NOW)
    assert not outcome.error and its.alone == [NEW] and world.issue.title == NEW
    await tk.sync_case_routed(world.db, a, BEHAVIORS, base_url=BASE, now=NOW)
    assert its.alone == [NEW]


@pytest.mark.asyncio
async def test_a_record_with_no_title_is_written_once_and_not_when_the_ticket_is_right(
    world: World,  # noqa: F811
    its: Titled,
) -> None:
    a = await _open(world)
    _forget(a)
    await world.pull(a)
    assert its.alone == [] and _record(a)["title_written"] == a.title
    _forget(a)
    world.issue.title = "A former title"
    await world.pull(a)
    assert its.alone == [a.title]
    await _quiet(world, its, a)


@pytest.mark.asyncio
async def test_a_title_a_person_wrote_stays_until_the_case_is_renamed(world: World, its: Titled) -> None:  # noqa: F811
    a = await _open(world)
    world.issue.title = "Ask the desk team first"
    outcome = await world.pull(a)
    await world.pull(a)
    assert world.issue.title == "Ask the desk team first" and its.alone == []
    assert _record(a)["remote_title"] == "Ask the desk team first" and _record(a)["state"] == "in_sync"
    assert any("Ask the desk team first" in note for note in outcome.notes)
    (event,) = [e for e in world.db.added if getattr(e, "reason", "") == tk.TICKET_RENAMED_REASON]
    assert event.case_id == a.id and "Ask the desk team first" in event.to_value
    a.title = NEW
    await world.pull(a)
    assert world.issue.title == NEW and "remote_title" not in _record(a)


@pytest.mark.asyncio
async def test_a_ticket_written_elsewhere_or_closed_is_never_renamed(world: World, its: Titled) -> None:  # noqa: F811
    a = await _open(world)
    linked = [{**t, "sync": {**t["sync"], "origin": ownership.LINKED}} for t in a.tickets]
    opened, a.tickets, a.title = a.tickets, linked, NEW
    await world.pull(a)
    assert "remote_title" not in _record(a)
    a.tickets = opened
    world.issue.status = "done"
    await world.pull(a)
    assert its.alone == [] and world.issue.title != NEW


@pytest.mark.asyncio
async def test_a_refused_title_is_an_error_after_the_read_until_it_is_written(world: World, its: Titled) -> None:  # noqa: F811
    a = await _open(world)
    a.title, its.refuse_title = NEW, True
    for _ in range(2):
        assert (await world.pull(a)).error
        assert _record(a)["state"] == "error" and "former title" in _record(a)["error"]
        assert SHARED in _record(a)["fix"]
    # A status read alone (an inbound event) does not clear it.
    await tk.pull_ticket_status(world.db, a, cast(Any, its), SYNC, now=NOW)
    assert _record(a)["state"] == "error"
    its.refuse_title = False
    assert not (await world.pull(a)).error
    record = _record(a)
    assert record["state"] == "in_sync" and not {"error", "fix", "fix_code", "title_refused"} & set(record)


@pytest.mark.asyncio
async def test_a_refused_title_is_an_error_on_every_case_and_tried_once_per_lap(world: World, its: Titled) -> None:  # noqa: F811
    await _share(world)
    a, b, c = world.cases
    a.title, its.refuse_title = NEW, True
    tried: list[str] = []
    refuse = its.rewrite_title

    async def _counted(key: str, title: str) -> None:
        tried.append(title)
        await refuse(key, title)

    its.rewrite_title = _counted  # type: ignore[method-assign]

    async def _lap(start: Any) -> None:
        for n, case in enumerate((a, b, c)):
            now = start + timedelta(seconds=n)
            await tk.sync_case(
                world.db,
                case,
                cast(Any, its),
                SYNC,
                integration="int-default",
                base_url=BASE,
                now=now,
                read_after=start,
            )

    await _lap(NOW)
    assert tried == [f"{NEW} (and 2 more CTEM cases)"]
    assert [_record(case)["state"] for case in (a, b, c)] == ["error"] * 3
    its.refuse_title = False
    await _lap(NOW + timedelta(hours=1))
    assert len(tried) == 2 and world.issue.title == f"{NEW} (and 2 more CTEM cases)"
    assert [_record(case)["state"] for case in (a, b, c)] == ["in_sync"] * 3


@pytest.mark.asyncio
async def test_steps_and_a_title_both_refused_are_both_owed(world: World, its: Titled) -> None:  # noqa: F811
    a = await _open(world)
    a.title, its.refuse_title = NEW, True
    await world.pull(a)
    a.tickets = [
        {**t, "sync": {**t["sync"], "undelivered_steps": ["Do it"], "error": "the approved steps are refused"}}
        for t in a.tickets
    ]
    await world.pull(a)
    # The steps went through, the title did not: the case still says so.
    assert "undelivered_steps" not in _record(a) and _record(a)["state"] == "error"
    assert "former title" in _record(a)["error"]


@pytest.mark.asyncio
async def test_a_shared_ticket_follows_its_first_case_alone(world: World, its: Titled) -> None:  # noqa: F811
    await _share(world)
    a, b, c = world.cases
    b.title = "Another title for the second case"
    await _quiet(world, its, a, b, c)
    a.title = NEW
    await world.pull(c)
    assert world.issue.title == f"{NEW} (and 2 more CTEM cases)" and len(its.alone) == 1
    assert {_record(case)["title_written"] for case in (a, b, c)} == {world.issue.title}
    await _quiet(world, its, a, b, c)


@pytest.mark.asyncio
async def test_a_description_a_person_edited_stays_and_the_title_follows(world: World, its: Titled) -> None:  # noqa: F811
    await _share(world)
    a, b, c = world.cases
    world.issue.body += "\nAsk Bob before the restart"
    body = world.issue.body
    await world.one(a, detach=True)
    assert world.issue.body == body and world.issue.title == f"{b.title} (and 1 more CTEM case)"
    await _quiet(world, its, b, c)
    b.title = NEW
    await world.pull(b)
    assert world.issue.body == body and world.issue.title == f"{NEW} (and 1 more CTEM case)"


@pytest.mark.asyncio
async def test_every_writer_of_the_title_records_it(world: World, its: Titled) -> None:  # noqa: F811
    # Create, then the shared rendering, then the ticket a case leaves.
    a = await _open(world)
    await _quiet(world, its, a)
    a.tickets, its.issues = [], {}
    await _share(world)
    a, b, c = world.cases
    await _quiet(world, its, a, b, c)
    await world.one(a, detach=True)
    await _quiet(world, its, b, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("on_reopen", ["reopen", "linked"])
async def test_a_reopened_ticket_records_its_title(world: World, its: Titled, on_reopen: str) -> None:  # noqa: F811
    sync = TicketingSync(on_reopen=cast(Any, on_reopen))
    a = await _open(world, sync)
    a.state = "resolved"
    assert (await world.pull(a)).action == "pushed" and world.issue.status == "done"
    a.state, a.title = "remediating", NEW
    await tk.push_case_state(world.db, a, cast(Any, its), sync, base_url=BASE, now=NOW)
    assert its.writes[-1] == NEW and _record(a)["title_written"] == NEW
    await _quiet(world, its, a)


@pytest.mark.asyncio
async def test_a_shared_reopening_records_the_title_on_every_case(world: World, its: Titled) -> None:  # noqa: F811
    await _share(world)
    a, b, c = world.cases
    for case in world.cases:
        case.tickets = [{**t, "status": "done", "sync": {**t["sync"], "closed_by_case": True}} for t in case.tickets]
    world.issue.status, a.title = "done", NEW
    await tk.push_case_state(world.db, b, cast(Any, its), SYNC, base_url=BASE, now=NOW)
    assert {_record(case)["title_written"] for case in (a, b, c)} == {f"{NEW} (and 2 more CTEM cases)"}


@pytest.mark.asyncio
async def test_a_moved_ticket_keeps_the_title_it_was_closed_with(world: World, its: Titled) -> None:  # noqa: F811
    a = await _open(world)
    a.title = NEW
    await tk._move_ticket(world.db, a, BEHAVIORS, a.tickets[0], to=["infra"], links=[], now=NOW)
    assert world.issue.status == "cancelled" and its.writes[-1] == NEW
    assert a.tickets[0]["sync"]["title_written"] == NEW and ticket_state.is_retired(a.tickets[0])


@pytest.mark.asyncio
async def test_a_long_title_is_cut_to_the_tracker_and_written_once(world: World, its: Titled) -> None:  # noqa: F811
    its.provider = "servicenow"
    await _share(world)
    a, b, c = world.cases
    a.title = "Restore the sensor on " + "every device of the site " * 20
    await world.pull(a)
    assert len(world.issue.title) <= 160 and world.issue.title.endswith("(and 2 more CTEM cases)")
    await _quiet(world, its, a, b, c)
    assert (
        sn_tk.ServiceNowAdapter("https://sn.example", {})
        ._body(tk.shared_draft([a, b, c], SYNC, correlation="xtm-ctem-1", provider="servicenow", now=NOW))[
            "short_description"
        ]
        .endswith("(and 2 more CTEM cases)")
    )


def test_a_title_is_cut_to_the_limit_of_its_tracker() -> None:
    long = "word " * 100
    limits = {key: system.title_limit for key, system in contract.ticketing_providers().items()}
    assert limits == {"github": 250, "jira": 250, "servicenow": 160}
    assert len(tk.ticket_title(long)) <= 250 and tk.ticket_title(long, 160) == tk.ticket_title(long, 160).strip()


@pytest.mark.asyncio
async def test_each_adapter_writes_the_title_alone_and_reads_it_with_the_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"sys_id": "1", "number": "INC1", "state": "1", "short_description": "Held"}
    adapters: dict[str, tuple[Any, str, Any, dict[str, Any]]] = {
        "jira": (
            jira_tk.JiraAdapter("https://jira.example", {}, "ITS"),
            "ITS-1",
            {"key": "ITS-1", "fields": {"summary": "Held", "status": {"name": "To Do"}}},
            {"fields": {"summary": NEW}},
        ),
        "servicenow": (sn_tk.ServiceNowAdapter("https://sn.example", {}), "INC1", [row], {"short_description": NEW}),
        "github": (
            gh_tk.GitHubIssuesAdapter("token", "acme/app"),
            "acme/app#1",
            {"number": 1, "state": "open", "title": "Held"},
            {"title": NEW},
        ),
    }
    for adapter, key, answer, sent in adapters.values():
        calls: list[tuple[str, dict[str, Any]]] = []

        async def _call(
            method: str, _path: str, _action: str, *, _seen: Any = calls, _answer: Any = answer, **kw: Any
        ) -> Any:
            _seen.append((method, kw))
            return _answer

        monkeypatch.setattr(adapter, "_call", _call)
        assert (await adapter.read_status(key)).title == "Held" and len(calls) == 1
        await adapter.rewrite_title(key, NEW)
        assert [kw["json"] for method, kw in calls if method != "get"] == [sent]
