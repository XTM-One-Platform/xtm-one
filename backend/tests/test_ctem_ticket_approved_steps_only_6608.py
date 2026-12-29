# SPDX-License-Identifier: Apache-2.0
"""#6608: the steps a person approved are the only instruction of a case ticket.

- With approved steps the trigger's fix and the generic done condition are left out, on Jira, GitHub and
  ServiceNow, on a ticket of one case and in each section of a shared one; a target version stays.
- With no room for one step, a line says they are on the case: the trigger's fix never comes back.
- A ticket written before this rule is corrected once when it carries approved steps, never when it carries
  none, and never over what a person wrote.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import REMEDIATION_KINDS, CtemCase
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_ticket_ownership_6448 import (  # noqa: F401
    APPROVED,
    BASE,
    KEY,
    NOW,
    SYNC,
    Session,
    Sync,
    Tracker,
    _case,
    _created,
    _legacy,
    _no_reads,
    _old_body,
    _record,
    _relink,
    sync,
)

LOCATE = ["Ask the holder where the Mac is", "Do not wipe the Mac, retire it or remove it from Intune"]


def _stale(title: str = "Locate mac-7", **kw: Any) -> CtemCase:
    return _case(title, **{"remediation_kind": "decommission", "trigger_path": "stale_asset", **kw})


def _before_6608(body: str, case: CtemCase, *, steps: bool = True) -> str:
    """*body* as the sync wrote it before #6608: the trigger's fix above the steps, the generic done condition."""
    if not steps:
        return body
    version = f"**Target version:** `{case.fixed_version}`\n\n" if case.fixed_version else ""
    fix = f"**Fix:** {ownership.fix_words(case.remediation_kind)}"
    fix += f" to `{case.fixed_version}`" if case.fixed_version else ""
    head = f"{tk.STEPS_SECTION_HEADING}\n\n"
    assert head + version in body and tk.STEPS_DONE_LINE in body
    return body.replace(head + version, f"{head}{fix}\n\n").replace(tk.STEPS_DONE_LINE, tk.DONE_WHEN_LINE)


async def _opened_before(case: CtemCase, tracker: Tracker, steps: list[str], *, recorded: bool = True) -> str:
    """A ticket the sync opened in the #5688 format, its record as that release left it."""
    await _created(case, tracker, steps)
    tracker.body = _before_6608(tracker.body, case, steps=bool(steps))
    record = _record(case)
    record |= {"body_format": tk.BODY_FORMAT_5688, "body_digest": ownership.body_digest(tracker.body)}
    record.pop("rendered")
    if not recorded:
        record.pop("plan_steps", None)
    return tracker.body


def _only_the_steps(text: str) -> bool:
    return "Fix:" not in text and "Decommission" not in text and tk.DONE_WHEN_LINE not in text


# --- The text ------------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["jira", "github", "servicenow"])
def test_the_approved_steps_are_the_only_instruction(provider: str) -> None:
    case = _stale()
    draft = tk.draft_of(case, SYNC, provider=provider, base_url=BASE, now=NOW, steps=LOCATE)
    for text in (draft.description, contract.markdown_to_plain(draft.description)):
        assert _only_the_steps(text) and tk.STEPS_DONE_LINE in text
        assert all(f"{n}. {step}" in text for n, step in enumerate(LOCATE, 1))


def test_without_approved_steps_the_fix_and_the_done_condition_stay() -> None:
    lines = tk.draft_of(_stale(), SYNC, base_url=BASE, now=NOW, provider="jira").description.split("\n")
    at = lines.index(tk.STEPS_SECTION_HEADING)
    assert lines[at + 1 : at + 7] == ["", "**Fix:** Decommission", "", tk.DONE_WHEN_HEADING, "", tk.DONE_WHEN_LINE]
    versioned = tk.draft_of(
        _case(remediation_kind="upgrade", fixed_version="3.0.15"), SYNC, now=NOW, provider="jira"
    ).description
    assert "**Fix:** Upgrade to `3.0.15`" in versioned and "Target version" not in versioned


def test_a_target_version_stays_beside_the_steps() -> None:
    case = _case(remediation_kind="upgrade", fixed_version="3.0.15")
    text = tk.draft_of(case, SYNC, now=NOW, steps=LOCATE, provider="jira").description
    assert "**Target version:** `3.0.15`" in text and "Fix:" not in text


@pytest.mark.parametrize("version", [None, "3.0.15"])
def test_with_no_room_for_one_step_the_ticket_says_where_they_are(version: str | None) -> None:
    case = _stale(fixed_version=version)
    limit = contract.ticketing_provider("servicenow").description_limit
    bare = len(tk.draft_of(case, SYNC, provider="servicenow", base_url=BASE, now=NOW).description)
    # The assets fill the whole description.
    assets = (["a" * (limit - bare - len(tk.ASSETS_SECTION_HEADING) - 6)], 0)
    draft = tk.draft_of(case, SYNC, provider="servicenow", base_url=BASE, now=NOW, steps=LOCATE, assets=assets)
    lines = draft.description.split("\n")
    assert tk.STEPS_ON_CASE_LINE in lines and tk.STEPS_DONE_LINE in lines and tk.STEPS_HEADING not in lines
    assert _only_the_steps(draft.description) and len(contract.markdown_to_plain(draft.description)) <= limit


def test_steps_cut_in_the_middle_leave_a_true_done_condition() -> None:
    steps = [f"step {n} " + "x" * 600 for n in range(20)]
    text = tk.draft_of(_stale(), SYNC, provider="servicenow", base_url=BASE, now=NOW, steps=steps).description
    assert (
        len(text) <= contract.ticketing_provider("servicenow").description_limit
        and "1. step 0" in text
        and "20. step" not in text
    )
    assert tk.STEPS_CUT_LINE in text and tk.STEPS_DONE_LINE in text and _only_the_steps(text)


@pytest.mark.parametrize("provider", ["jira", "servicenow"])
def test_each_section_of_a_shared_ticket_follows_its_own_rule(provider: str) -> None:
    planned, bare = _stale(), _stale("Retire mac-8", created_at=NOW + timedelta(minutes=1))
    draft = tk.shared_draft(
        [planned, bare], SYNC, correlation="xtm-ctem-abc", provider=provider, now=NOW, plans={planned.id: LOCATE}
    )
    _head, one, two = draft.description.split(tk.SHARED_SECTION_PREFIX)
    assert _only_the_steps(one) and tk.STEPS_DONE_LINE in one and LOCATE[1] in one
    assert "**Fix:** Decommission" in two and tk.DONE_WHEN_LINE in two and tk.STEPS_DONE_LINE not in two


def test_a_shared_ticket_with_no_room_for_steps_names_the_case() -> None:
    cases = [_stale(f"Locate mac-{n}", created_at=NOW + timedelta(minutes=n)) for n in range(9)]
    plans = {c.id: LOCATE for c in cases}
    draft = tk.shared_draft(cases, SYNC, correlation="xtm-ctem-abc", provider="servicenow", now=NOW, plans=plans)
    assert tk.STEPS_ON_CASE_LINE in draft.description and _only_the_steps(draft.description)
    assert len(draft.description) <= contract.ticketing_provider("servicenow").description_limit


# --- What the sync recognises as its own -----------------------------------------------------


@pytest.mark.parametrize("kind", REMEDIATION_KINDS)
@pytest.mark.parametrize("version", [None, "1.2.3"])
def test_every_kind_of_fix_line_is_the_sync_s_own(kind: str, version: str | None) -> None:
    case = _case(remediation_kind=kind, fixed_version=version)
    new = tk.draft_of(case, SYNC, now=NOW, steps=LOCATE, provider="jira").description
    for old in (_before_6608(new, case), f"Fix: {kind}" + (f" to {version}" if version else "")):
        assert ownership.dropped_lines(old, new) == []
        assert ownership.dropped_lines(contract.markdown_to_plain(old), new) == []


def test_the_new_sentences_are_the_sync_s_own_and_other_words_are_not() -> None:
    own = [tk.STEPS_DONE_LINE, tk.STEPS_ON_CASE_LINE, tk.DONE_WHEN_LINE, "**Target version:** `1.2.3`"]
    assert ownership.dropped_lines("\n".join(own), "") == []
    assert ownership.dropped_lines("Fix: ask Ana first", "") == ["Fix: ask Ana first"]


# --- Tickets already open ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False])
async def test_an_open_ticket_with_steps_is_corrected_once(sync: Sync, recorded: bool) -> None:  # noqa: F811
    case, tracker = _stale(), Tracker()
    APPROVED[case.id] = LOCATE
    old = await _opened_before(case, tracker, LOCATE, recorded=recorded)
    assert "**Fix:** Decommission" in old
    for minutes in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
    assert tracker.writes == ["body"] and tracker.comments == []
    assert _only_the_steps(tracker.body) and all(step in tracker.body for step in LOCATE)
    record = _record(case)
    assert record["body_format"] == tk.BODY_FORMAT and record["plan_steps"] == LOCATE
    assert record["body_digest"] == ownership.body_digest(tracker.body)


@pytest.mark.asyncio
async def test_an_open_ticket_without_steps_is_left_byte_identical(sync: Sync) -> None:  # noqa: F811
    case, tracker = _stale(), Tracker()
    old = await _opened_before(case, tracker, [])
    for minutes in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
    assert tracker.body == old and tracker.writes == [] and tracker.comments == []
    assert _record(case)["body_format"] == tk.BODY_FORMAT


@pytest.mark.asyncio
async def test_a_ticket_edited_by_hand_keeps_its_text(sync: Sync) -> None:  # noqa: F811
    case, tracker = _stale(), Tracker()
    await _opened_before(case, tracker, LOCATE)
    edited = tracker.body = tracker.body.replace("**Fix:** Decommission", "Locate the Mac only")
    for minutes in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
    assert tracker.body == edited and tracker.writes == [] and len(tracker.comments) == 1
    assert ownership.KEPT_EDITED in tracker.comments[0]


@pytest.mark.asyncio
async def test_a_correction_keeps_the_severity_taken_from_the_shown_priority(sync: Sync) -> None:  # noqa: F811
    case, tracker = _stale(severity=None), Tracker()
    await _opened_before(case, tracker, LOCATE)
    tracker.body = tracker.body.replace("**Severity:** not set", "**Severity:** P1 (default policy)")
    _record(case)["body_digest"] = ownership.body_digest(tracker.body)
    await sync(case, tracker, NOW)
    assert tracker.writes == ["body"] and "**Severity:** P1 (default policy)" in tracker.body


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", REMEDIATION_KINDS)
async def test_a_kept_ticket_of_any_kind_with_no_digest_is_corrected(sync: Sync, kind: str) -> None:  # noqa: F811
    """A ticket older than the digest, whose Fix line an earlier release took for a person's words."""
    case = _stale(remediation_kind=kind)
    APPROVED[case.id] = LOCATE
    _legacy(case)
    _record(case)["body_kept"] = ownership.KEPT_DROPS
    body = _old_body(case, *LOCATE).replace("Fix: patch", f"Fix: {ownership.fix_words(kind)}")
    tracker = Tracker(body, labels=("xtm-ctem", tk.correlation_of(case)))
    for minutes in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
    assert tracker.writes == ["body"] and tracker.comments == [] and _only_the_steps(tracker.body)
    assert "body_kept" not in _record(case)


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["a person's line", "a person's line, no steps", "another plan in a comment"])
async def test_a_kept_ticket_that_must_stay_is_left_in_silence(sync: Sync, why: str) -> None:  # noqa: F811
    case = _stale()
    APPROVED[case.id] = [] if why.endswith("no steps") else LOCATE
    _legacy(case)
    _record(case)["body_kept"] = ownership.KEPT_DROPS
    body = _old_body(case, *APPROVED[case.id])
    if why.startswith("a person's line"):
        body += "\nAsk Ana before you start"
    if why == "another plan in a comment":
        _record(case)["comment_plan"] = ownership.body_digest("Reimage the host")
    tracker = Tracker(body, labels=("xtm-ctem", tk.correlation_of(case)))
    for minutes in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
    assert tracker.body == body and tracker.writes == [] and tracker.comments == []
    assert _record(case)["body_kept"] == ownership.KEPT_DROPS


@pytest.mark.asyncio
@pytest.mark.parametrize("digest", [True, False])
async def test_steps_handed_later_take_the_fix_line_away(digest: bool) -> None:
    case, tracker = _stale(), Tracker()
    await _created(case, tracker, [])
    assert "**Fix:** Decommission" in tracker.body and tk.DONE_WHEN_LINE in tracker.body
    db = cast(AsyncSession, Session(case))
    for plan in (LOCATE, ["Ask the manager instead"]):
        if not digest:
            _record(case).pop("body_digest")
        done = await tk.deliver_steps(db, case, tracker, SYNC, plan, base_url=BASE, now=NOW)
        assert done.rewritten and _only_the_steps(tracker.body) and tk.STEPS_DONE_LINE in tracker.body
        assert all(step in tracker.body for step in plan)
    assert LOCATE[0] not in tracker.body and tracker.comments == []


# --- Shared tickets already open -----------------------------------------------------------------


async def _shared_before(first: CtemCase, second: CtemCase, tracker: Tracker, steps: list[str]) -> str:
    """A ticket two cases share, rendered for both in the #5688 format."""
    db = cast(AsyncSession, Session(first, second))
    await _created(first, tracker, steps)
    await _relink(second, tracker)
    await tk.sync_case(db, second, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW)
    if steps:
        head, one, two = tracker.body.split(tk.SHARED_SECTION_PREFIX)
        one = one.replace("### Steps\n\n", "### Steps\n\n**Fix:** Decommission\n\n")
        one = one.replace(tk.STEPS_DONE_LINE, tk.DONE_WHEN_LINE)
        tracker.body = tk.SHARED_SECTION_PREFIX.join([head, one, two])
    for case in (first, second):
        _record(case).update(body_format=tk.BODY_FORMAT_5688, body_digest=ownership.body_digest(tracker.body))
    tracker.writes.clear()
    return tracker.body


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [LOCATE, []])
@pytest.mark.parametrize("edited", [False, True])
async def test_a_shared_ticket_of_the_same_cases_is_corrected_once(steps: list[str], edited: bool) -> None:
    first, second = _stale(), _stale("Retire mac-8", created_at=NOW + timedelta(minutes=1))
    tracker = Tracker()
    old = await _shared_before(first, second, tracker, steps)
    if edited:
        old = tracker.body = old + "\nThe window is Friday 22:00."
    db = cast(AsyncSession, Session(first, second))
    for case in (second, first, second, first):
        await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW)
    assert KEY in str(first.tickets) and _record(first)["body_format"] == _record(second)["body_format"]
    assert _record(first)["body_format"] == tk.BODY_FORMAT
    if edited or not steps:
        assert tracker.body == old and tracker.writes == [] and len(tracker.comments) == int(bool(steps))
        return
    assert tracker.writes == ["update:None", "body"] and tracker.comments == []
    _head, one, two = tracker.body.split(tk.SHARED_SECTION_PREFIX)
    assert _only_the_steps(one) and LOCATE[1] in one
    assert "**Fix:** Decommission" in two and tk.DONE_WHEN_LINE in two
