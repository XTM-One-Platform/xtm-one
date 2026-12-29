# SPDX-License-Identifier: Apache-2.0
"""#6871: one fixed label on every CTEM ticket, found by its reference, and an origin nobody can type.

- Every ticket carries ``xtm-ctem`` and the labels of the settings, no label per case.
- The creation is recorded and committed before the tracker is called: a ticket whose answer is lost is found again.
- The whole reference is compared, every match is read, a detached ticket is never taken back.
- A ticket is the sync's own only by a record: the marks a person can type prove nothing.

The two real adapters run on a tracker held in memory, on the single-target sync and on a team's behaviour.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.github import ticketing as gh_tk
from app.integrations.providers.jira import ticketing as jira_tk
from app.integrations.providers.jira._common import markdown_to_adf
from app.integrations.providers.servicenow import ticketing as sn_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.ctem.ticketing.ticket_behaviors import DEFAULT_ID
from app.services.ctem.ticketing.ticket_contract import RemoteTicket, TicketDraft, TicketingError, is_refusal
from app.services.organization.profile import TicketingSync
from tests.test_ctem_ticket_ownership_6448 import NOW, Session, _case, _no_reads  # noqa: F401

SYNC = TicketingSync(labels=["security"])
LATER = NOW + timedelta(minutes=6)


class _Store:
    """What a tracker holds, whichever way it is asked: ``{number: {title, body, labels, state, created}}``."""

    def __init__(self) -> None:
        self.held: dict[int, dict[str, Any]] = {}
        self.clock = NOW + timedelta(seconds=1)
        self.creates = 0
        self.searches: list[Any] = []
        #: ``lost``: the ticket is created and the answer never comes. ``refused``: the tracker says no.
        self.answer = ""
        #: A new ticket is not in the search index yet.
        self.unindexed = False

    def write(self, title: str, body: str, labels: list[str], *, state: str = "open", days: int = 0) -> int:
        number = len(self.held) + 1
        self.held[number] = {
            "title": title,
            "body": body,
            "labels": list(labels),
            "state": state,
            "created": self.clock - timedelta(days=days),
        }
        return number

    def open(self, title: str, body: str, labels: list[str]) -> int:
        if self.answer == "refused":
            raise TicketingError("HTTP 422", refused=True)
        self.creates += 1
        number = self.write(title, body, labels)
        if self.answer == "lost":
            raise TicketingError("the tracker did not answer")
        return number

    def search(self, labels: set[str]) -> list[int]:
        return [n for n, t in self.held.items() if labels & set(t["labels"]) and not self.unindexed]


class GitHub(gh_tk.GitHubIssuesAdapter):
    def __init__(self) -> None:
        super().__init__("token", "acme/app")
        self.store = _Store()

    def key(self, number: int) -> str:
        return f"acme/app#{number}"

    def _row(self, number: int) -> dict[str, Any]:
        t = self.store.held[number]
        return {
            "number": number,
            "title": t["title"],
            "body": t["body"],
            "state": t["state"],
            "labels": [{"name": name} for name in t["labels"]],
            "created_at": f"{t['created']:%Y-%m-%dT%H:%M:%SZ}",
        }

    async def _call(self, method: str, path: str, action: str, **kwargs: Any) -> Any:
        if method == "get" and path.endswith("/issues"):
            params = kwargs["params"]
            self.store.searches.append(params)
            rows = [self._row(n) for n in self.store.search({params["labels"]})]
            page = params["page"]
            return rows[(page - 1) * 100 : page * 100]
        if method == "post" and path.endswith("/issues"):
            body = kwargs["json"]
            return self._row(self.store.open(body["title"], body["body"], body["labels"]))
        number = int(path.split("/")[4])
        held = self.store.held[number]
        if path.endswith("/labels"):
            held["labels"] += [x for x in kwargs["json"]["labels"] if x not in held["labels"]]
        elif method == "patch":
            held.update({k: v for k, v in kwargs["json"].items() if k in ("title", "body", "state")})
        return self._row(number)


class Jira(jira_tk.JiraAdapter):
    def __init__(self) -> None:
        super().__init__("https://jira.example", {}, "ITS")
        self.store = _Store()

    def key(self, number: int) -> str:
        return f"ITS-{number}"

    def _row(self, number: int) -> dict[str, Any]:
        t = self.store.held[number]
        done = t["state"] == "closed"
        return {
            "key": self.key(number),
            "fields": {
                "summary": t["title"],
                "description": markdown_to_adf(t["body"]),
                "labels": t["labels"],
                "created": f"{t['created']:%Y-%m-%dT%H:%M:%S}.000+0000",
                "status": {
                    "name": "Done" if done else "To Do",
                    "statusCategory": {"key": "done" if done else "new"},
                },
            },
        }

    async def resolve_priority(self, draft: TicketDraft) -> str:
        return str(draft.priority)

    async def _call(self, method: str, path: str, action: str, **kwargs: Any) -> Any:
        if path == "search/jql":
            jql, token = kwargs["json"]["jql"], int(kwargs["json"].get("nextPageToken") or 0)
            self.store.searches.append(jql)
            labels = set(re.findall(r'"(xtm-ctem[\w-]*)"', jql))
            rows = [self._row(n) for n in self.store.search(labels)][token * 100 :]
            return {"issues": rows[:100], **({"nextPageToken": str(token + 1)} if len(rows) > 100 else {})}
        if method == "post" and path == "issue":
            fields = kwargs["json"]["fields"]
            self.written = fields["description"]
            number = self.store.open(fields["summary"], self.draft.description, fields["labels"])
            return {"key": self.key(number)}
        number = int(path.split("/")[1].split("-")[1])
        held = self.store.held[number]
        for change in (kwargs.get("json") or {}).get("update", {}).get("labels", []):
            if change.get("add") and change["add"] not in held["labels"]:
                held["labels"].append(change["add"])
        return self._row(number)

    async def create(self, draft: TicketDraft) -> RemoteTicket:
        self.draft = draft
        return await super().create(draft)


@pytest.fixture(params=[GitHub, Jira], ids=["github", "jira"])
def tracker(request: pytest.FixtureRequest) -> Any:
    return request.param()


@pytest.fixture(params=["", "infra"], ids=["single", "team"])
def target(request: pytest.FixtureRequest) -> str:
    return str(request.param)


class Recording(Session):
    """A session that keeps what the case held at each commit."""

    def __init__(self, *cases: CtemCase) -> None:
        super().__init__(*cases)
        self.saved: list[list[dict[str, Any]]] = []

    async def commit(self) -> None:
        self.saved.append([dict(t) for t in self.cases[0].tickets or []])

    async def execute(self, _statement: Any) -> Any:
        rows = [c for c in self.cases if c.tickets]
        return type("R", (), {"scalars": lambda self: type("S", (), {"all": lambda s: list(rows)})()})()


async def _open(case: CtemCase, tracker: Any, target: str, now: datetime = NOW, *others: CtemCase) -> tk.SyncOutcome:
    db = Recording(case, *others)
    outcome = await tk.ensure_ticket(
        cast(AsyncSession, db), case, tracker, SYNC, integration="i", now=now, target=target, steps=["Patch it"]
    )
    tracker.db = db
    return outcome


def _reference(case: CtemCase, target: str) -> str:
    return tt.correlation_for(tk.correlation_of(case), target or DEFAULT_ID)


def _held(case: CtemCase, target: str) -> dict[str, Any]:
    ticket = tk.managed_ticket(case, target)
    assert ticket is not None
    return ticket


# --- Labels --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_created_ticket_has_the_fixed_label_and_the_ones_of_the_settings(tracker: Any, target: str) -> None:
    case = _case()
    assert (await _open(case, tracker, target)).created
    assert tracker.store.held[1]["labels"] == ["security", "xtm-ctem"]
    assert _held(case, target)["sync"]["origin"] == ownership.CREATED


@pytest.mark.asyncio
async def test_a_relinked_ticket_gets_the_labels_and_keeps_its_own(tracker: Any) -> None:
    case = _case()
    number = tracker.store.write("Theirs", "By hand", ["theirs", "xtm-ctem-review"])
    outcome = await tk.relink_ticket(
        cast(AsyncSession, Session(case)), case, tracker, SYNC, integration="i", key=tracker.key(number), now=NOW
    )
    assert outcome.action == "relinked"
    assert tracker.store.held[number]["labels"] == ["theirs", "xtm-ctem-review", "security", "xtm-ctem"]


@pytest.mark.asyncio
async def test_a_relink_says_the_labels_the_tracker_refused(tracker: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case()
    number = tracker.store.write("Theirs", "By hand", [])

    async def _refused(_key: str, _labels: list[str]) -> None:
        raise TicketingError("HTTP 403")

    monkeypatch.setattr(tracker, "add_labels", _refused)
    outcome = await tk.relink_ticket(
        cast(AsyncSession, Session(case)), case, tracker, SYNC, integration="i", key=tracker.key(number), now=NOW
    )
    assert outcome.action == "relinked" and any("labels" in n and "HTTP 403" in n for n in outcome.notes)


# --- The creation is recorded before the tracker is called ---------------------------------


@pytest.mark.asyncio
async def test_the_creation_is_committed_before_the_call_and_shows_no_ticket(tracker: Any, target: str) -> None:
    case = _case()
    seen: list[Any] = []
    create = tracker.create

    async def _create(draft: TicketDraft) -> RemoteTicket:
        # What another worker, the case page and the daily cap read while the tracker answers.
        seen.append((tracker_db.saved[-1], tk.with_read_age(case, now=NOW), list(tracker_db.added)))
        return cast(RemoteTicket, await create(draft))

    tracker.create = _create
    tracker_db = Added(case)
    await tk.ensure_ticket(cast(AsyncSession, tracker_db), case, tracker, SYNC, integration="i", now=NOW, target=target)
    ((saved, shown, events),) = seen
    record = saved[0]["sync"]
    assert record["correlation"] == _reference(case, target) and record["attempted_at"] == NOW.isoformat()
    assert record.get("target", "") == target and saved[0]["key"] == ""
    assert shown == [] and events == []
    assert [t["key"] for t in case.tickets] == [tracker.key(1)]


class Added(Recording):
    """:class:`Recording` that also keeps the rows added: a ``ticket`` event is what the daily cap counts."""

    def __init__(self, *cases: CtemCase) -> None:
        super().__init__(*cases)
        self.added: list[Any] = []

    def add(self, row: object) -> None:
        self.added.append(row)


@pytest.mark.asyncio
async def test_a_ticket_whose_answer_was_lost_is_found_and_is_the_syncs_own(tracker: Any, target: str) -> None:
    case = _case()
    tracker.store.answer = "lost"
    assert (await _open(case, tracker, target)).error
    assert tk.managed_ticket(case, target) is None
    tracker.store.answer = ""
    outcome = await _open(case, tracker, target, LATER)
    assert not outcome.created and tracker.store.creates == 1
    ticket = _held(case, target)
    assert ticket["key"] == tracker.key(1) and ticket["sync"]["origin"] == ownership.CREATED
    assert ticket["sync"]["plan_steps"] == ["Patch it"] and tk.pending_creation(case, target) is None


@pytest.mark.asyncio
async def test_a_ticket_not_in_the_search_yet_is_waited_for(tracker: Any, target: str) -> None:
    case = _case()
    tracker.store.answer, tracker.store.unindexed = "lost", True
    await _open(case, tracker, target)
    tracker.store.answer = ""
    searched = len(tracker.store.searches)
    # Asked again at once, by a person too: the tracker is not called, no second ticket.
    outcome = await _open(case, tracker, target, NOW + timedelta(minutes=1))
    assert "looked for again" in outcome.error and len(tracker.store.searches) == searched
    tracker.store.unindexed = False
    await _open(case, tracker, target, LATER)
    assert tracker.store.creates == 1 and _held(case, target)["key"] == tracker.key(1)


@pytest.mark.asyncio
async def test_a_creation_that_never_reached_the_tracker_is_sent_again_after_the_wait(
    tracker: Any, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case()
    create = tracker.create

    async def _cut(_draft: TicketDraft) -> RemoteTicket:
        raise TicketingError("the connection was cut")

    monkeypatch.setattr(tracker, "create", _cut)
    await _open(case, tracker, target)
    monkeypatch.setattr(tracker, "create", create)
    assert (await _open(case, tracker, target, LATER)).created and tracker.store.creates == 1


@pytest.mark.asyncio
async def test_a_refusal_leaves_nothing_to_look_for_and_a_person_retries_at_once(tracker: Any, target: str) -> None:
    case = _case()
    tracker.store.answer = "refused"
    assert (await _open(case, tracker, target)).error
    pending = tk.pending_creation(case, target)
    assert pending is not None and "attempted_at" not in pending["sync"] and pending["sync"]["error"] == "HTTP 422"
    tracker.store.answer = ""
    assert (await _open(case, tracker, target, NOW + timedelta(seconds=5))).created


@pytest.mark.asyncio
async def test_a_search_that_fails_keeps_what_is_still_unanswered(
    tracker: Any, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case()
    tracker.store.answer = "lost"
    await _open(case, tracker, target)

    async def _down(_references: list[str], *, since: Any = None) -> list[RemoteTicket]:
        raise TicketingError("HTTP 401", refused=True)

    with monkeypatch.context() as patched:
        patched.setattr(tracker, "find_all", _down)
        assert (await _open(case, tracker, target, LATER)).error == "HTTP 401"
    pending = tk.pending_creation(case, target)
    assert (
        pending is not None and pending["sync"]["attempted_at"] == NOW.isoformat() and pending["sync"]["attempts"] == 2
    )
    tracker.store.answer = ""
    await _open(case, tracker, target, NOW + timedelta(hours=1))
    assert tracker.store.creates == 1 and _held(case, target)["sync"]["origin"] == ownership.CREATED


@pytest.mark.asyncio
async def test_a_search_is_bounded_by_the_recorded_creation_alone(tracker: Any) -> None:
    case = _case()
    tracker.store.answer = "lost"
    await _open(case, tracker, "")
    assert all("since" not in s and "created >=" not in s for s in tracker.store.searches)
    tracker.store.searches.clear()
    await _open(case, tracker, "", LATER)
    # A day of margin: Jira reads the date in the time zone of the account.
    day = f"{NOW - timedelta(days=1):%Y-%m-%d}"
    assert tracker.store.searches and all(day in str(s) for s in tracker.store.searches)


@pytest.mark.asyncio
async def test_a_case_merged_with_an_unanswered_creation_looks_for_the_reference_it_was_sent_with(tracker: Any) -> None:
    source, case = _case(), _case()
    tracker.store.answer = "lost"
    await _open(source, tracker, "")
    case.tickets = [dict(t) for t in source.tickets]
    tracker.store.answer = ""
    await _open(case, tracker, "", LATER)
    assert tracker.store.creates == 1 and _held(case, "")["key"] == tracker.key(1)


# --- What the search takes -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_case_that_lost_its_record_finds_an_older_shared_ticket(tracker: Any, target: str) -> None:
    """The ticket is older than the case that joined it, and is the sync's own by the record of the other case."""
    case, other = _case(), _case()
    body = tk.shared_draft(
        [other, case], SYNC, correlation=_reference(other, target), base_url="https://xtm.example", provider="github"
    ).description
    number = tracker.store.write("Shared", body, ["xtm-ctem"], days=90)
    record = {"provider": tracker.provider, "origin": ownership.CREATED, **({"target": target} if target else {})}
    other.tickets = [{"integration": "i", "key": tracker.key(number), "status": "open", "sync": record}]
    await _open(case, tracker, target, NOW, other)
    ticket = _held(case, target)
    assert tracker.store.creates == 0 and ticket["key"] == tracker.key(number)
    assert ticket["sync"]["origin"] == ownership.CREATED


def test_a_case_whose_section_was_cut_is_still_named() -> None:
    """#6870 leaves the heading alone when there is no room for a section: its link names the case."""
    cases = [_case(title=f"Case {n}", id=uuid.uuid4()) for n in range(12)]
    draft = tk.shared_draft(
        cases, SYNC, correlation=_reference(cases[0], "infra"), base_url="https://xtm.example", provider="servicenow"
    )
    assert tk.SECTIONS_CUT_LINE in draft.description
    from app.integrations.providers.jira._common import adf_to_marked_text

    for text in (draft.description, adf_to_marked_text(markdown_to_adf(draft.description))):
        assert ownership.references_in(text) == {_reference(c, "infra") for c in cases}


@pytest.mark.asyncio
async def test_two_behaviours_of_one_case_in_one_repository_each_find_their_own(tracker: Any) -> None:
    case = _case()
    bodies = {t: f"By {t or 'default'}\n\n---\n{tk.reference_line(_reference(case, t))}" for t in ("infra", "")}
    numbers = {t: tracker.store.write(t, body, ["xtm-ctem"]) for t, body in bodies.items()}
    for team, number in numbers.items():
        fresh = _case()
        fresh.id = case.id
        await _open(fresh, tracker, team)
        assert _held(fresh, team)["key"] == tracker.key(number)
    assert tracker.store.creates == 0


@pytest.mark.asyncio
async def test_a_detached_ticket_does_not_hide_the_other_one(tracker: Any, target: str) -> None:
    case = _case()
    line = tk.reference_line(_reference(case, target))
    gone = tracker.store.write("Detached", line, ["xtm-ctem"])
    kept = tracker.store.write("The one", line, ["xtm-ctem"], days=2)
    sync = {"origin": ownership.CREATED, "retired_at": "x", "detached_at": "x", "target": target}
    case.tickets = [{"integration": "i", "key": tracker.key(gone), "status": "open", "sync": sync}]
    await _open(case, tracker, target)
    assert tracker.store.creates == 0 and _held(case, target)["key"] == tracker.key(kept)


@pytest.mark.asyncio
async def test_the_newest_open_match_is_taken(tracker: Any) -> None:
    case = _case()
    line = tk.reference_line(_reference(case, ""))
    tracker.store.write("Old", line, ["xtm-ctem"], days=9)
    newest = tracker.store.write("New", line, ["xtm-ctem"], days=1)
    tracker.store.write("Closed", line, ["xtm-ctem"], state="closed")
    await _open(case, tracker, "")
    assert _held(case, "")["key"] == tracker.key(newest)


@pytest.mark.asyncio
async def test_every_page_of_the_search_is_read(tracker: Any) -> None:
    case = _case()
    for _ in range(230):
        tracker.store.write("Another", tk.reference_line("xtm-ctem-0000000000000000"), ["xtm-ctem"])
    number = tracker.store.write("Mine", tk.reference_line(_reference(case, "")), ["xtm-ctem"])
    await _open(case, tracker, "")
    assert tracker.store.creates == 0 and _held(case, "")["key"] == tracker.key(number)


@pytest.mark.asyncio
async def test_a_search_too_long_to_read_opens_nothing(tracker: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gh_tk, "MAX_SEARCH_PAGES", 1)
    monkeypatch.setattr(jira_tk, "MAX_SEARCH_PAGES", 1)
    case = _case()
    for _ in range(101):
        tracker.store.write("Another", "", ["xtm-ctem"])
    assert "more than 100" in (await _open(case, tracker, "")).error
    assert tracker.store.creates == 0


@pytest.mark.asyncio
async def test_a_ticket_an_older_release_labelled_is_still_found(tracker: Any, target: str) -> None:
    """During a rollout, and for a ticket adopted before #6871, whose description does not name the reference."""
    case = _case()
    number = tracker.store.write("Adopted", "By hand", [_reference(case, target)], days=30)
    await _open(case, tracker, target)
    assert tracker.store.creates == 0 and _held(case, target)["key"] == tracker.key(number)
    assert _held(case, target)["sync"]["origin"] == ownership.LINKED


@pytest.mark.asyncio
async def test_a_person_who_edits_the_reference_away_changes_nothing_while_the_case_holds_the_ticket(
    tracker: Any, target: str
) -> None:
    case = _case()
    await _open(case, tracker, target)
    tracker.store.held[1]["body"] = "Rewritten by hand"
    searched = len(tracker.store.searches)
    assert (await _open(case, tracker, target, LATER)).notes == ["already linked"]
    assert tracker.store.creates == 1 and len(tracker.store.searches) == searched


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["", "lost", "refused", "no_comment"])
async def test_a_reopened_case_opens_one_linked_ticket_with_the_reference_of_its_behaviour(
    tracker: Any, target: str, answer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``on_reopen: linked`` opens the new ticket once too, whatever happens to the answer."""
    case = _case()
    await _open(case, tracker, target)
    held = _held(case, target)
    held["status"], held["sync"]["closed_by_case"] = "done", True
    tracker.store.held[1]["state"] = "closed"
    later = NOW + timedelta(hours=1)
    tracker.store.clock = later + timedelta(seconds=1)
    db = cast(AsyncSession, Recording(case))

    async def _push(now: datetime) -> tk.SyncOutcome:
        return await tk.push_case_state(db, case, tracker, TicketingSync(on_reopen="linked"), now=now, target=target)

    async def _comment(_key: str, _text: str) -> None:
        if answer == "no_comment" and tracker.failing:
            raise TicketingError("HTTP 403", refused=True)

    monkeypatch.setattr(tracker, "comment", _comment)
    tracker.failing = True
    tracker.store.answer = answer if answer != "no_comment" else ""
    first = await _push(later)
    assert bool(first.error) is bool(answer)
    tracker.failing, tracker.store.answer = False, ""
    if answer in ("lost", "no_comment"):
        assert "looked for" in (await _push(later + timedelta(minutes=1))).error
        # A read of the closed ticket in between rebuilds its record: the creation stays on it.
        await tk.pull_ticket_status(db, case, tracker, SYNC, now=later + timedelta(minutes=2), target=target)
        assert _held(case, target)["sync"]["reopen_asked_at"] == later.isoformat()
    if answer:
        assert (await _push(later + timedelta(minutes=6))).created
    assert len(tracker.store.held) == 2
    ticket = _held(case, target)
    assert ticket["key"] == tracker.key(2) and ticket["sync"]["origin"] == ownership.CREATED
    assert ticket["sync"]["correlation"] == _reference(case, target)
    assert ownership.references_in(tracker.store.held[2]["body"]) == {_reference(case, target)}
    assert not any((t.get("sync") or {}).get("reopen_asked_at") for t in case.tickets)


# --- Whose ticket it is --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_hand_written_ticket_with_both_marks_is_a_persons(tracker: Any) -> None:
    case = _case()
    reference = _reference(case, "")
    body = f"What I wrote\n\n{tk.reference_line(reference)}"
    number = tracker.store.write("My title", body, ["xtm-ctem", reference])
    before = dict(tracker.store.held[number])
    db = cast(AsyncSession, Session(case))
    await tk.relink_ticket(db, case, tracker, TicketingSync(), integration="i", key=tracker.key(number), now=NOW)
    assert _held(case, "")["sync"]["origin"] == ownership.LINKED
    case.state = "resolved"

    async def _comment(_key: str, _text: str) -> None:
        return None

    tracker.comment = _comment
    await tk.sync_case(db, case, tracker, TicketingSync(), integration="i", now=LATER)
    assert tracker.store.held[number] == before


@pytest.mark.asyncio
async def test_a_marked_ticket_older_than_the_creation_is_not_the_syncs_own(tracker: Any) -> None:
    """Only a ticket created since the recorded call, whose own text names the reference, is that call's."""
    case = _case()
    line = tk.reference_line(_reference(case, ""))
    case.tickets = [
        {
            "integration": "i",
            "key": "",
            "sync": {"pending_create": True, "attempted_at": NOW.isoformat(), "next_retry_at": NOW.isoformat()},
        }
    ]
    tracker.store.write("By hand", line, ["xtm-ctem"], days=3)
    await _open(case, tracker, "", LATER)
    assert _held(case, "")["sync"]["origin"] == ownership.LINKED


@pytest.mark.asyncio
async def test_servicenow_finds_and_proves_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its reference is a field people do not write: a record found by it is still asked who opened it."""
    case = _case()
    reference = _reference(case, "")
    adapter = sn_tk.ServiceNowAdapter("https://sn.example", {}, "incident")
    row = {
        "sys_id": "1",
        "number": "INC1",
        "state": "1",
        "correlation_id": reference,
        "description": tk.reference_line(reference),
        "sys_created_on": "2026-01-01 00:00:00",
    }
    queries: list[str] = []

    async def _call(_method: str, _url: str, _action: str, **kwargs: Any) -> Any:
        queries.append(kwargs["params"]["sysparm_query"])
        return [row]

    monkeypatch.setattr(adapter, "_call", _call)
    await _open(case, adapter, "")
    ticket = _held(case, "")
    assert queries == [f"correlation_id={reference}"] and "origin" not in ticket["sync"]
    assert await tk.ticket_origin(case, ticket, adapter) == ownership.CREATED


@pytest.mark.parametrize(
    "status, refused", [(400, True), (403, True), (404, True), (408, False), (502, False), (None, False)]
)
def test_only_an_answer_that_says_no_is_a_refusal(status: int | None, refused: bool) -> None:
    assert is_refusal(status) is refused
    assert jira_tk.jira_failure(status, "x").refused is refused


@pytest.mark.asyncio
async def test_a_ticket_another_case_follows_is_settled_by_its_record(tracker: Any) -> None:
    """A record older than the origin does not say: it is left for the ticket to answer, never taken for a person's."""
    case, other = _case(), _case()
    number = tracker.store.write(
        "Shared", tk.reference_line(_reference(other, "")), ["xtm-ctem", _reference(other, "")]
    )
    other.tickets = [{"integration": "i", "key": tracker.key(number), "status": "open", "sync": {"state": "in_sync"}}]
    db = cast(AsyncSession, Recording(case, other))
    await tk.relink_ticket(db, case, tracker, SYNC, integration="i", key=tracker.key(number), now=NOW)
    assert _held(case, "")["sync"]["origin"] == ownership.CREATED


def test_a_reference_is_read_whole() -> None:
    base = "xtm-ctem-0123456789abcdef"
    assert ownership.references_in(f"XTM One reference: `{base}-infra`") == {f"{base}-infra"}
    assert ownership.references_in(f"Correlation: {base} (keep it: XTM One finds this ticket by it)") == {base}
    assert ownership.references_in(f"see {base}") == set()
