# SPDX-License-Identifier: Apache-2.0
"""#6865: the description of an open ticket follows its case.

- A changed title, asset list, severity or SLA date is written once, with no comment, on the three trackers and on
  the single-target and the per-team sync; no other field is sent.
- A ticket the sync wrote before digests were recorded is told by its text: one still in the sync's own words is
  corrected, one with a corrected version, fix or step, or with a person's note, stays byte for byte.
- A description that stays and no longer matches makes the case say so, until somebody corrects it.
- A release that rewords the template, a tracker that reformats the text and a first pass write nothing by themselves.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_ticket_ownership_6448 import (  # noqa: F401
    APPROVED,
    BASE,
    NOW,
    STEPS,
    SYNC,
    Session,
    Sync,
    _case,
    _created,
    _no_reads,
    _record,
    _relink,
    sync,
)
from tests.test_ctem_ticket_untouched_body_6608 import History, _change


class Reworded(History):
    """A tracker holding the text in its own shape: plain text on ServiceNow, other spacing elsewhere."""

    def __init__(self, provider: str = "jira", **kw: Any) -> None:
        super().__init__(**kw)
        self.provider = provider

    def _held(self) -> None:
        if self.provider == "servicenow":
            self.body = contract.markdown_to_plain(self.body)
        self.body = self.body.replace("\n\n", "\n \n") + "\n"

    async def create(self, draft: tk.TicketDraft) -> tk.RemoteTicket:
        remote = await super().create(draft)
        self._held()
        return remote

    async def rewrite_body(self, key: str, draft: tk.TicketDraft) -> None:
        await super().rewrite_body(key, draft)
        self._held()


def _upgrade(**kw: Any) -> CtemCase:
    return _case(**{"remediation_kind": "upgrade", "fixed_version": "1.2.3", **kw})


async def _open(case: CtemCase, tracker: Any, run: Sync, steps: list[str] | None = None) -> str:
    """A ticket the sync opened and has synced once."""
    APPROVED[case.id] = steps or []
    await _created(case, tracker, steps or [])
    await run(case, tracker, NOW)
    tracker.writes.clear()
    tracker.comments.clear()
    return cast(str, tracker.body)


def _frozen(case: CtemCase, tracker: Any) -> None:
    """The record of a ticket the sync rewrote before digests, then kept for a person's edit."""
    record = _record(case)
    for key in ("body_digest", "rendered", "description_outdated"):
        record.pop(key, None)
    record |= {"body_format": tk.BODY_FORMAT, "kept_check": tk.KEPT_CHECK, "body_kept": ownership.KEPT_DROPS}
    tracker.edited = True


async def _passes(run: Sync, case: CtemCase, tracker: Any, count: int = 3, start: int = 1) -> list[tk.SyncOutcome]:
    return [await run(case, tracker, NOW + timedelta(minutes=start + n)) for n in range(count)]


def _state(case: CtemCase) -> tuple[Any, Any]:
    return _record(case)["state"], _record(case).get("description_outdated")


# --- The case changes --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["jira", "github", "servicenow"])
async def test_each_change_of_the_case_is_written_once_with_no_comment(
    sync: Sync,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    case, tracker = _case(), Reworded(provider)
    await _open(case, tracker, sync, STEPS)
    tracker.priority, tracker.due = "Set by Ana", "2027-06-01"

    def _title() -> None:
        case.title = "Patch OpenSSL on web-2"

    def _severity() -> None:
        case.severity = "P3"

    def _sla() -> None:
        case.sla_due_at = NOW + timedelta(days=30)

    changes = [
        (_title, "Patch OpenSSL on web-2"),
        (lambda: _change(case, "assets", monkeypatch), "web-3"),
        (_severity, "P3"),
        (_sla, f"{NOW + timedelta(days=30):%Y-%m-%d}"),
    ]
    for n, (change, said) in enumerate(changes, 1):
        assert said not in tracker.body
        change()
        await _passes(sync, case, tracker, start=10 * n)
        assert said in tracker.body and all(step in tracker.body for step in STEPS)
        assert tracker.writes == ["body"] * n and tracker.comments == [] and _state(case) == ("in_sync", None)
    # The description alone is written: the priority and the due date a person set stay.
    assert (tracker.priority, tracker.due) == ("Set by Ana", "2027-06-01")


@pytest.mark.asyncio
async def test_a_breached_sla_is_one_write(sync: Sync) -> None:  # noqa: F811
    case, tracker = _case(), Reworded()
    await _open(case, tracker, sync)
    late = 60 * 24 * 8
    case.sla_breached_at = case.sla_due_at
    for day in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=late, days=day))
    assert tracker.writes == ["body"] and tracker.body.count("(breached)") == 1


@pytest.mark.asyncio
async def test_new_wording_in_a_release_writes_nothing(sync: Sync, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    case, tracker = _case(), Reworded()
    await _open(case, tracker, sync)
    monkeypatch.setattr(tk, "DONE_WHEN_LINE", "The fix is everywhere; XTM One checks again.")
    await _passes(sync, case, tracker)
    assert tracker.writes == [] and _state(case) == ("in_sync", None)


@pytest.mark.asyncio
async def test_the_severity_shown_by_the_case_is_the_current_one(
    sync: Sync,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shown = ["high"]

    async def _shown(_db: Any, case: CtemCase) -> str:
        return shown[0]

    monkeypatch.setattr(tk, "_shown_priority", _shown)
    case, tracker = _case(severity=None), Reworded()
    await _open(case, tracker, sync)
    before = tracker.body.split("\n")[0]
    shown[0] = "low"
    await _passes(sync, case, tracker)
    assert tracker.writes == ["body"]
    assert tracker.body.split("\n")[0] != before and tk.ticket_severity(None, "low")[0] in tracker.body


@pytest.mark.asyncio
@pytest.mark.parametrize("waived", [False, True])
async def test_the_assets_a_policy_leaves_off_stay_off(monkeypatch: pytest.MonkeyPatch, waived: bool) -> None:
    from app.services.ctem.assets import case_versions as ctem_case_versions

    async def _scope(_db: Any, _case: Any, *, policy: Any = None, now: Any = None) -> dict[str, Any]:
        return {"names": ["web-1"] if policy else ["web-1", "excluded-9"], "more": 0}

    monkeypatch.setattr(ctem_case_versions, "ticket_scope", _scope)
    monkeypatch.setattr(ctem_case_versions, "policy_active", lambda _sync: True)
    draft = await tk.own_draft(
        cast(AsyncSession, Session()), _case(), SYNC, provider="jira", now=NOW, record={"policy_waived": waived or None}
    )
    assert ("excluded-9" in draft.description) is waived


@pytest.mark.asyncio
async def test_two_cases_of_one_ticket_write_it_once_in_a_lap() -> None:
    first, second = _case(), _case("Retire mac-8", created_at=NOW + timedelta(minutes=1))
    tracker, db = Reworded(), cast(AsyncSession, Session(first, second))

    async def _lap(minutes: int) -> None:
        for case in (first, second):
            at = NOW + timedelta(minutes=minutes)
            await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=at)

    await _created(first, tracker, STEPS)
    await _relink(second, tracker)
    await _lap(1)
    tracker.writes.clear()
    tracker.comments.clear()
    first.severity, second.severity = "P3", "P4"
    for minutes in (2, 3):
        await _lap(minutes)
    assert tracker.writes == ["body"] and tracker.comments == []
    assert "P3" in tracker.body and "P4" in tracker.body and all(step in tracker.body for step in STEPS)
    assert _state(first) == _state(second) == ("in_sync", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["done", "cancelled"])
async def test_a_closed_ticket_is_never_written(sync: Sync, status: str) -> None:  # noqa: F811
    case, tracker = _case(), Reworded()
    old = await _open(case, tracker, sync)
    ticket = tk.managed_ticket(case)
    assert ticket is not None
    case.tickets = [{**ticket, "status": status}]
    case.title = "Patch OpenSSL on web-2"
    answer = await tk.follow_description(cast(AsyncSession, Session(case)), case, tracker, SYNC, now=NOW, base_url=BASE)
    assert answer == ("", []) and tracker.body == old and tracker.writes == []


# --- Records from before digests ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["jira", "github", "servicenow"])
async def test_a_ticket_the_sync_froze_on_its_own_rewrite_is_corrected_once(
    sync: Sync,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    case, tracker = _upgrade(), Reworded(provider)
    await _open(case, tracker, sync, STEPS)
    _frozen(case, tracker)
    _change(case, "both", monkeypatch)
    case.severity = "P3"
    await _passes(sync, case, tracker)
    assert tracker.writes == ["body"] and tracker.comments == []
    assert "Locate three Macs" in tracker.body and "web-3" in tracker.body and "P3" in tracker.body
    assert _state(case) == ("in_sync", None) and not _record(case).get("body_kept")


CORRECTED = {
    "the target version": (STEPS, "`1.2.3`", "`1.2.5`"),
    "the version of the fix": ([], "to `1.2.3`", "to `1.2.5`"),
    "the fix": ([], "**Fix:** Upgrade", "**Fix:** Apply the patch"),
    "a step": (STEPS, STEPS[0], "Take two backups"),
    "a step taken out": (STEPS, f"1. {STEPS[0]}\n", ""),
    "a note under Why": ([], "## Why\n", "## Why\nAna has two of them\n"),
    "a note under the assets": ([], "- web-1", "- web-1\n- web-9 is Ana's, call her first"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("what", CORRECTED)
async def test_what_a_person_corrected_stays_and_the_case_says_it(
    sync: Sync,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    steps, old, new = CORRECTED[what]
    case, tracker = _upgrade(), Reworded()
    await _open(case, tracker, sync, steps)
    if old not in tracker.body:  # The per-team list has one line per team.
        old, new = "web-1, web-2", "web-1, web-2\n- web-9 is Ana's, call her first"
    assert old in tracker.body
    mine = tracker.body = tracker.body.replace(old, new, 1)
    _frozen(case, tracker)
    case.severity = "P3"
    await _passes(sync, case, tracker)
    assert tracker.body == mine and tracker.writes == [] and tracker.comments == []
    assert _state(case) == ("out_of_date", ownership.OUTDATED_KEPT)


@pytest.mark.asyncio
async def test_an_asset_list_replaced_by_a_sentence_stays(sync: Sync) -> None:  # noqa: F811
    case, tracker = _upgrade(), Reworded()
    await _open(case, tracker, sync, STEPS)
    head, _, rest = tracker.body.partition("## Affected assets")
    mine = f"{head}## Affected assets\n\nThe current list is [on the case]({BASE}/ctem/cases/{case.id}).\n\n"
    mine = tracker.body = f"{mine}## Done when{rest.partition('## Done when')[2]}"
    _frozen(case, tracker)
    case.severity = "P3"
    await _passes(sync, case, tracker)
    assert tracker.body == mine and tracker.writes == [] and tracker.comments == []
    assert _state(case) == ("out_of_date", ownership.OUTDATED_KEPT)


@pytest.mark.asyncio
async def test_an_old_history_stamp_beside_a_digest_does_not_keep_the_text(sync: Sync) -> None:  # noqa: F811
    case, tracker = _case(), Reworded()
    await _open(case, tracker, sync, STEPS)
    record = _record(case)
    record.pop("rendered")
    record |= {"kept_check": tk.KEPT_CHECK}
    tracker.edited = True
    assert record["body_digest"] and not record.get("body_kept")
    case.title = "Patch OpenSSL on two servers"
    await _passes(sync, case, tracker)
    assert tracker.writes == ["body"] and tracker.comments == [] and case.title in tracker.body
    assert _state(case) == ("in_sync", None)


@pytest.mark.asyncio
async def test_a_version_corrected_by_hand_is_said_even_when_the_case_did_not_change(sync: Sync) -> None:  # noqa: F811
    case, tracker = _upgrade(), Reworded()
    await _open(case, tracker, sync, STEPS)
    mine = tracker.body = tracker.body.replace("1.2.3", "1.2.5")
    _frozen(case, tracker)
    await _passes(sync, case, tracker)
    assert tracker.body == mine and _state(case) == ("out_of_date", ownership.OUTDATED_KEPT)


@pytest.mark.asyncio
async def test_the_first_pass_on_a_ticket_already_right_writes_nothing(sync: Sync) -> None:  # noqa: F811
    case, tracker = _upgrade(), Reworded()
    old = await _open(case, tracker, sync, STEPS)
    _record(case).pop("rendered")
    await _passes(sync, case, tracker)
    assert tracker.body == old and tracker.writes == [] and _record(case)["rendered"]
    assert _state(case) == ("in_sync", None)


@pytest.mark.asyncio
async def test_a_pass_writes_so_many_descriptions_and_the_others_say_they_wait() -> None:
    case, tracker = _case(), Reworded()
    db = cast(AsyncSession, Session(case))
    await _created(case, tracker, [])
    case.severity = "P3"

    async def _pass(left: int) -> tk.SyncOutcome:
        budget = tk.DescriptionBudget(left=left)
        return await tk.sync_case(
            db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW, budget=budget
        )

    outcome = await _pass(0)
    assert tracker.writes == [] and not outcome.error and _state(case) == ("out_of_date", ownership.OUTDATED_WAITING)
    await _pass(1)
    assert tracker.writes == ["body"] and _state(case) == ("in_sync", None)


# --- What the case says --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_edited_description_is_said_out_of_date_until_somebody_corrects_it(sync: Sync) -> None:  # noqa: F811
    case, tracker = _case(), Reworded()
    await _open(case, tracker, sync)
    mine = tracker.body = tracker.body.replace("## Why\n", "## Why\nAna has two of them\n")
    await _passes(sync, case, tracker)
    # Edited, and it still says what the case says: nothing to tell.
    assert _state(case) == ("in_sync", None)
    case.severity = "P3"
    outcomes = await _passes(sync, case, tracker, start=10)
    assert tracker.body == mine and tracker.writes == [] and tracker.comments == []
    assert _state(case) == ("out_of_date", ownership.OUTDATED_KEPT)
    assert [any("no longer matches the case" in n for n in o.notes) for o in outcomes] == [True, False, False]
    assert not any(o.error for o in outcomes)
    # It was read well: it is not late, and agents and the case page read the same state.
    read = tk.with_read_age(case, NOW + timedelta(minutes=13))[0]["sync"]
    assert read["state"] == "out_of_date" and "read_overdue" not in read and not read.get("error")
    late = tk.with_read_age(case, NOW + timedelta(days=2))[0]["sync"]
    assert late["read_overdue"] is True
    tracker.body = tracker.body.replace("P1", "P3")
    await _passes(sync, case, tracker, start=20)
    assert _state(case) == ("in_sync", None) and "Ana has two of them" in tracker.body and tracker.writes == []


@pytest.mark.asyncio
async def test_a_refused_description_is_an_error_until_it_is_written(sync: Sync) -> None:  # noqa: F811
    case, tracker = _case(), Reworded()
    old = await _open(case, tracker, sync)
    write = tracker.rewrite_body

    async def _refuse(key: str, draft: tk.TicketDraft) -> None:
        raise tk.TicketingError("the description cannot be edited")

    cast(Any, tracker).rewrite_body = _refuse
    case.severity = "P3"
    outcome = (await _passes(sync, case, tracker, 1))[0]
    assert "cannot be edited" in outcome.error and tracker.body == old
    assert _state(case) == ("out_of_date", ownership.OUTDATED_REFUSED)
    cast(Any, tracker).rewrite_body = write
    await _passes(sync, case, tracker, start=5)
    assert tracker.writes == ["body"] and _state(case) == ("in_sync", None)


@pytest.mark.asyncio
async def test_an_inventory_that_does_not_answer_never_empties_the_asset_list(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import case_versions as ctem_case_versions

    case, tracker = _case(), Reworded()
    db = cast(AsyncSession, Session(case))
    await _created(case, tracker, [])
    old = tracker.body

    async def _nothing(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"names": [], "more": 0}

    monkeypatch.setattr(ctem_case_versions, "ticket_scope", _nothing)
    await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW)
    assert tracker.body == old and tracker.writes == []
    assert _state(case) == ("out_of_date", ownership.OUTDATED_NO_ASSETS)


@pytest.mark.asyncio
async def test_a_refresh_brings_no_step_the_ticket_never_listed(sync: Sync) -> None:  # noqa: F811
    case, tracker = _case(), Reworded()
    await _open(case, tracker, sync)
    APPROVED[case.id] = STEPS
    case.severity = "P3"
    await _passes(sync, case, tracker)
    assert tracker.writes == ["body"] and "P3" in tracker.body
    assert not any(step in tracker.body for step in STEPS) and "**Fix:**" in tracker.body


# --- The asset CSV -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_asset_csv_is_dated_and_names_the_current_list() -> None:
    link = f"{BASE}/ctem/cases/1"
    tracker = Reworded()
    await tk.attach_assets(tracker, "ITS-7", "name\nweb-1", now=NOW, link=link)
    assert "on 2026-12-22" in tracker.comments[0] and link in tracker.comments[0]
    named: list[str] = []

    async def _attach(_key: str, name: str, _text: str) -> None:
        named.append(name)

    cast(Any, tracker).attach = _attach
    await tk.attach_assets(tracker, "ITS-7", "name\nweb-1", now=NOW, link=link)
    assert named == ["affected-assets-2026-12-22.csv"]
