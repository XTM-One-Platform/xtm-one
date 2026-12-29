# SPDX-License-Identifier: Apache-2.0
"""#6608: a ticket nobody edited is corrected though its case changed since, and a kept one repeats no step.

- With no digest, a case renamed or given other assets no longer passes for a person's words, once the tracker's
  history says that the description never changed, or (#6865) once the text holds nothing but what the sync
  writes. With a person's words in it, or with a step the case does not hold, the text stays.
- A ticket already kept for this reason is corrected once, without a second comment.
- The comment on a kept description lists steps only when they are new to the ticket.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.github import ticketing as gh_tk
from app.integrations.providers.jira import ticketing as jira_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from tests.test_ctem_ticket_approved_steps_only_6608 import (
    LOCATE,
    _before_6608,
    _only_the_steps,
    _shared_before,
    _stale,
)
from tests.test_ctem_ticket_ownership_6448 import (  # noqa: F401
    APPROVED,
    BASE,
    KEY,
    NOW,
    SYNC,
    Session,
    Sync,
    Tracker,
    _created,
    _legacy,
    _no_reads,
    _old_body,
    _record,
    _relink,
    sync,
)


class History(Tracker):
    """A tracker that says whether a ticket's description changed since it was created."""

    def __init__(self, *a: Any, edited: bool = False, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.edited = edited
        self.asked = 0

    async def body_untouched(self, key: str) -> bool:
        self._check()
        self.asked += 1
        return not self.edited

    async def rewrite_body(self, key: str, draft: tk.TicketDraft) -> None:
        await super().rewrite_body(key, draft)
        self.edited = True


async def _without_digest(case: CtemCase, tracker: Tracker, *, kept: bool = False, steps: list[str] = LOCATE) -> str:
    """A ticket opened before #6448 in the #5688 format; *kept*: as the first #6608 build left it."""
    APPROVED[case.id] = steps
    await _created(case, tracker, steps)
    tracker.body = _before_6608(tracker.body, case, steps=bool(steps))
    record = _record(case)
    record.pop("body_digest")
    record["body_format"] = tk.BODY_FORMAT_5688
    if kept:
        record |= {"body_format": tk.BODY_FORMAT, "body_kept": ownership.KEPT_DROPS}
    return tracker.body


NOTE = "Ana has two of them"


def _noted(body: str) -> str:
    """*body* with the note a person added under "Why" (the first one on a shared ticket)."""
    head = "Why\n"
    assert head in body
    return body.replace(head, f"{head}\n{NOTE}\n", 1)


def _change(case: CtemCase, what: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if what in ("renamed", "both"):
        case.title = "Locate three Macs"
    if what in ("assets", "both"):
        from app.services.ctem.assets import case_versions as ctem_case_versions

        async def _scope(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {"names": ["web-2", "web-3"], "more": 0}

        async def _facts(*_a: Any, **_k: Any) -> list[tt.AssetFacts]:
            return [tt.AssetFacts("web-2"), tt.AssetFacts("web-3")]

        monkeypatch.setattr(ctem_case_versions, "ticket_scope", _scope)
        monkeypatch.setattr(tt, "case_asset_facts", _facts)


async def _three_passes(run: Sync, case: CtemCase, tracker: Tracker) -> None:
    for minutes in range(3):
        await run(case, tracker, NOW + timedelta(minutes=minutes))


@pytest.mark.asyncio
@pytest.mark.parametrize("kept", [False, True])
@pytest.mark.parametrize("what", ["renamed", "assets", "both"])
async def test_an_unedited_ticket_of_a_changed_case_is_corrected_once(
    sync: Sync,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    what: str,
    kept: bool,
) -> None:
    case, tracker = _stale(), History()
    await _without_digest(case, tracker, kept=kept)
    _change(case, what, monkeypatch)
    await _three_passes(sync, case, tracker)
    assert tracker.writes == ["body"] and tracker.comments == [] and tracker.asked == 1
    assert _only_the_steps(tracker.body) and all(step in tracker.body for step in LOCATE)
    assert str(case.title) in tracker.body and ("web-3" in tracker.body) is (what != "renamed")
    record = _record(case)
    assert not record.get("body_kept") and record["body_digest"] == ownership.body_digest(tracker.body)


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("what", ["renamed", "assets", "both"])
async def test_a_kept_ticket_without_approved_steps_is_compared_once_more(
    sync: Sync,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    what: str,
    edited: bool,
) -> None:
    case, tracker = _stale(), History(edited=edited)
    old = await _without_digest(case, tracker, kept=True, steps=[])
    if edited:
        old = tracker.body = _noted(old)
    _change(case, what, monkeypatch)
    await _three_passes(sync, case, tracker)
    assert tracker.asked == 1 and tracker.comments == []
    record = _record(case)
    assert record["kept_check"] == tk.KEPT_CHECK
    if edited:
        assert tracker.body == old and tracker.writes == [] and record["body_kept"] == ownership.KEPT_DROPS
        return
    assert tracker.writes == ["body"] and not record.get("body_kept")
    assert str(case.title) in tracker.body and ("web-3" in tracker.body) is (what != "renamed")
    assert record["body_digest"] == ownership.body_digest(tracker.body)


@pytest.mark.asyncio
async def test_a_kept_ticket_whose_steps_are_in_a_comment_alone_keeps_its_text(sync: Sync) -> None:  # noqa: F811
    case, tracker = _stale(), History()
    old = await _without_digest(case, tracker, kept=True, steps=[])
    _record(case)["comment_plan"] = ownership.body_digest("\n".join(LOCATE))
    case.title = "Locate three Macs"
    await _three_passes(sync, case, tracker)
    assert tracker.body == old and tracker.writes == [] and tracker.comments == [] and tracker.asked == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [False, True])
async def test_a_kept_shared_ticket_without_approved_steps_is_compared_once_more(edited: bool) -> None:
    first, second = _stale(), _stale("Retire mac-8", created_at=NOW + timedelta(minutes=1))
    tracker, db = History(), cast(AsyncSession, Session(first, second))
    await _shared_before(first, second, tracker, [])
    tracker.edited = edited
    tracker.body = tracker.body.replace(str(first.title), "Locate the lost Mac")
    if edited:
        tracker.body = _noted(tracker.body)
    old = tracker.body
    for case in (first, second):
        _record(case).pop("body_digest")
        _record(case).update(body_format=tk.BODY_FORMAT, body_kept=ownership.KEPT_DROPS)
    for case in (second, first, second):
        await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW)
    assert tracker.asked == 1 and tracker.comments == []
    if edited:
        assert tracker.body == old and tracker.writes == []
        assert all(_record(case)["kept_check"] == tk.KEPT_CHECK for case in (first, second))
        return
    assert tracker.writes == ["update:None", "body"] and str(first.title) in tracker.body
    assert "Locate the lost Mac" not in tracker.body
    assert not _record(first).get("body_kept") and not _record(second).get("body_kept")


@pytest.mark.parametrize("marker", ["## ", ""])
def test_the_heading_of_a_shared_case_is_a_case_fact_and_a_step_is_not(marker: str) -> None:
    heading = f"{marker}Case: [Locate the lost Mac]({BASE}/ctem/cases/1)"
    steps = ["1. Case: [Open it](https://tracker.example/1)", "Case: ask Ana first"]
    assert ownership.without_case_facts("\n".join([heading, *steps])).split("\n") == steps


@pytest.mark.asyncio
async def test_a_kept_ticket_without_approved_steps_that_loses_no_line_is_corrected(sync: Sync) -> None:  # noqa: F811
    case = _stale()
    _legacy(case)
    _record(case)["body_kept"] = ownership.KEPT_DROPS
    tracker = History(
        _old_body(case).replace("Fix: patch", "Fix: decommission"), labels=("xtm-ctem", tk.correlation_of(case))
    )
    await _three_passes(sync, case, tracker)
    assert tracker.writes == ["body"] and tracker.comments == [] and tracker.asked == 0
    assert not _record(case).get("body_kept")


@pytest.mark.asyncio
async def test_an_unedited_ticket_in_the_oldest_format_is_corrected_too(sync: Sync) -> None:  # noqa: F811
    case = _stale()
    APPROVED[case.id] = LOCATE
    _legacy(case)
    tracker = History(_old_body(case, *LOCATE), labels=("xtm-ctem", tk.correlation_of(case)))
    case.title = "Locate three Macs"
    await _three_passes(sync, case, tracker)
    assert tracker.writes == ["body"] and tracker.comments == [] and _only_the_steps(tracker.body)


@pytest.mark.asyncio
@pytest.mark.parametrize("kept", [False, True])
@pytest.mark.parametrize("why", ["edited", "no history", "a step the case does not hold"])
async def test_without_the_proof_the_text_stays_and_no_step_is_repeated(
    sync: Sync,  # noqa: F811
    why: str,
    kept: bool,
) -> None:
    case = _stale()
    tracker: Tracker = Tracker() if why == "no history" else History(edited=why == "edited")
    old = tracker.body = _noted(await _without_digest(case, tracker, kept=kept))
    case.title = "Locate three Macs"
    if why == "a step the case does not hold":
        _record(case)["plan_steps"] = LOCATE[:1]
    await _three_passes(sync, case, tracker)
    assert tracker.body == old and tracker.writes == [] and _record(case)["body_kept"] == ownership.KEPT_DROPS
    # The history is read when it can settle the question, and once.
    assert getattr(tracker, "asked", 0) == int(why == "edited")
    assert len(tracker.comments) == int(not kept)
    for said in tracker.comments:
        assert f"/ctem/cases/{case.id}" in said and tk.STEPS_HEADING not in said
        assert not any(step in said for step in LOCATE)


@pytest.mark.asyncio
async def test_a_history_that_cannot_be_read_writes_nothing_and_is_asked_again(sync: Sync) -> None:  # noqa: F811
    case, tracker = _stale(), History()
    old = await _without_digest(case, tracker)
    case.title = "Locate three Macs"
    answers = [tk.TicketingError("Jira did not answer")]

    async def _untouched(key: str) -> bool:
        if answers:
            raise answers.pop()
        return True

    cast(Any, tracker).body_untouched = _untouched
    await sync(case, tracker, NOW)
    assert tracker.body == old and tracker.writes == [] and tracker.comments == []
    await sync(case, tracker, NOW + timedelta(minutes=1))
    assert tracker.writes == ["body"] and tracker.comments == []


@pytest.mark.asyncio
async def test_a_kept_shared_ticket_lists_only_the_steps_new_to_it() -> None:
    first, second = _stale(), _stale("Retire mac-8", created_at=NOW + timedelta(minutes=1))
    APPROVED[second.id] = ["Ask for the Mac back"]
    tracker, db = History(), cast(AsyncSession, Session(first, second))
    await _created(first, tracker, LOCATE)
    edited = tracker.body = tracker.body.replace(LOCATE[0], "The Mac was found")
    await _relink(second, tracker)
    for case in (second, first, second):
        await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW)
    assert tracker.body == edited and len(tracker.comments) == 1
    assert "1. Ask for the Mac back" in tracker.comments[0] and not any(s in tracker.comments[0] for s in LOCATE)


# --- What the trackers answer ------------------------------------------------------------------


def _entry(field: str) -> dict[str, Any]:
    return {"items": [{"field": field, "fieldId": field}]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pages", "untouched"),
    [
        ([{"values": [], "total": 0, "isLast": True}], True),
        ([{"values": [_entry("status"), _entry("assignee")], "total": 2, "isLast": True}], True),
        ([{"values": [_entry("description")], "total": 1, "isLast": True}], False),
        # The change is on the second page.
        ([{"values": [_entry("status")], "total": 2}, {"values": [_entry("description")], "total": 2}], False),
        ([{"values": [_entry("status")], "total": 2}, {"values": [_entry("status")], "total": 2}], True),
        # An answer that does not say it is whole, or a history too long to read, proves nothing.
        ([{}], False),
        ([{"values": [_entry("status")]}, {"values": []}], False),
        ([{"values": [_entry("status")], "total": 99}] * jira_tk.MAX_HISTORY_PAGES, False),
    ],
)
async def test_jira_reads_the_whole_history(
    monkeypatch: pytest.MonkeyPatch, pages: list[dict[str, Any]], untouched: bool
) -> None:
    adapter, starts = jira_tk.JiraAdapter("https://jira.example", {}, "ITS"), []
    left = list(pages)

    async def _call(_method: str, path: str, _action: str, **kw: Any) -> Any:
        assert path == f"issue/{KEY}/changelog"
        starts.append(kw["params"]["startAt"])
        return left.pop(0)

    monkeypatch.setattr(adapter, "_call", _call)
    assert await adapter.body_untouched(KEY) is untouched
    assert starts == list(range(len(pages))) and left == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "untouched"),
    [
        ({"data": {"repository": {"issue": {"lastEditedAt": None}}}}, True),
        ({"data": {"repository": {"issue": {"lastEditedAt": "2026-12-20T08:00:00Z"}}}}, False),
        ({"data": {"repository": None}, "errors": [{"message": "refused"}]}, False),
        ({"data": None}, False),
    ],
)
async def test_github_says_whether_the_body_was_edited(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], untouched: bool
) -> None:
    adapter = gh_tk.GitHubIssuesAdapter("token", "acme/app")

    async def _call(method: str, path: str, _action: str, **kw: Any) -> Any:
        assert (method, path) == ("post", "graphql")
        assert kw["json"]["variables"] == {"owner": "acme", "name": "app", "number": 7}
        return answer

    monkeypatch.setattr(adapter, "_call", _call)
    assert await adapter.body_untouched("acme/app#7") is untouched
