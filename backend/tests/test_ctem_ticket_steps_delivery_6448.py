# SPDX-License-Identifier: Apache-2.0
"""#6448, slice 2: the approved steps reach a ticket whoever wrote it, and the answer says how.

- On a ticket a person wrote, one comment carries the case link, the steps and the affected assets, once per
  plan, on a relink, an adoption and a sync, on the single-target and the routed path.
- On a ticket several cases follow, a sync with steps rewrites the section of its case alone.
- A refusal of the ticketing system is an error in the answer and on the case's sync state until the next pass
  hands the steps over.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.organization import profile as oc
from tests.test_ctem_ticket_ownership_6448 import (  # noqa: F401
    APPROVED,
    BASE,
    BEHAVIORS,
    HAND,
    KEY,
    NOW,
    STEPS,
    SYNC,
    Session,
    Tracker,
    _case,
    _created,
    _no_reads,
    _record,
    _relink,
)
from tests.test_ctem_ticketing_routed import _team


class Desk:
    """``sync_one`` as the agent's tool calls it, on one case and one tracker."""

    def __init__(self, tracker: Tracker) -> None:
        self.tracker = tracker
        self.minutes = 0

    async def __call__(self, case: CtemCase, *others: CtemCase, **asked: Any) -> dict[str, Any]:
        self.minutes += 1
        db = cast(AsyncSession, Session(case, *others))
        now = NOW + timedelta(minutes=self.minutes)
        return await tk.sync_one(db, case, base_url=BASE, now=now, **asked)


@pytest.fixture(params=["single", "routed"])
def desk(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Desk:
    tracker = Tracker()
    teams = (_team("apps", "g-a", "APPS"),) if request.param == "routed" else ()
    behaviors = tb.TicketBehaviors(default_behavior=BEHAVIORS.default_behavior, teams=teams)

    async def _version(_db: Any) -> Any:
        return type("V", (), {"organization_id": _case().organization_id})()

    async def _load(*_a: Any) -> tb.TicketBehaviors:
        return behaviors

    async def _adapter(*_a: Any, **_k: Any) -> Tracker:
        return tracker

    async def _facts(*_a: Any, **_k: Any) -> list[tt.AssetFacts]:
        return [tt.AssetFacts("web-1"), tt.AssetFacts("web-2")]

    monkeypatch.setattr(oc, "current_version", _version)
    monkeypatch.setattr(tb, "load", _load)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    monkeypatch.setattr(tt, "case_asset_facts", _facts)
    return Desk(tracker)


def _carries_the_plan(comment: str, case: CtemCase) -> bool:
    wanted = [f"{BASE}/ctem/cases/{case.id}", "1. Take a backup", "2. Patch OpenSSL to 3.0.15", "web-1", "web-2"]
    return all(part in comment for part in wanted)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", [{"relink_key": KEY}, {"adopt_url": KEY}])
async def test_the_steps_are_one_comment_on_a_person_s_ticket(desk: Desk, how: dict[str, str]) -> None:
    case, tracker = _case(), desk.tracker
    before = tracker.fields()
    answer = await desk(case, rewrite_with=STEPS, **how)
    assert answer["steps_commented"] is True and answer["steps_rewritten"] is False and not answer["error"]
    assert any(note.endswith(ownership.KEPT_LINKED) for note in answer["notes"])
    assert _carries_the_plan(tracker.comments[-1], case)
    said = len(tracker.comments)
    # The same steps, a plain sync, the same link again: nothing more is said, and the answer says so.
    again = await desk(case, rewrite_with=STEPS)
    assert again["steps_commented"] is False and again["steps_rewritten"] is False
    assert any("a comment already carries these steps" in note for note in again["notes"])
    await desk(case)
    linked = await desk(case, rewrite_with=STEPS, **how)
    assert linked["code"] == "already_linked" and linked["steps_commented"] is False
    assert len(tracker.comments) == said
    # Another plan is one more comment.
    await desk(case, rewrite_with=["Reimage the host"])
    assert len(tracker.comments) == said + 1 and "1. Reimage the host" in tracker.comments[-1]
    assert tracker.fields() == before and tracker.writes == [] and _record(case)["state"] == "in_sync"


@pytest.mark.asyncio
async def test_a_refused_comment_is_an_error_until_the_next_pass_hands_it_over(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, tracker = _case(), desk.tracker
    await desk(case, relink_key=KEY)
    write = tracker.comment

    async def _refused(key: str, text: str) -> None:
        raise tk.TicketingError("Jira refused the comment", fix="reconnect", fix_code="reconnect_jira")

    monkeypatch.setattr(tracker, "comment", _refused)
    for asked in ({"rewrite_with": STEPS}, {}):
        answer = await desk(case, **asked)
        assert "Jira refused the comment" in answer["error"] and answer["steps_commented"] is False
        assert _record(case)["state"] == "error" and KEY in _record(case)["error"]
    # The status read alone never clears it.
    db = cast(AsyncSession, Session(case))
    await tk.pull_ticket_status(db, case, cast(Any, tracker), SYNC, now=NOW + timedelta(hours=1))
    assert _record(case)["state"] == "error" and _record(case)["fix_code"] == "reconnect_jira"
    monkeypatch.setattr(tracker, "comment", write)
    answer = await desk(case)
    assert answer["steps_commented"] is True and not answer["error"]
    assert len(tracker.comments) == 1 and _carries_the_plan(tracker.comments[0], case)
    assert _record(case)["state"] == "in_sync" and "undelivered_steps" not in _record(case)
    assert "error" not in _record(case) and tracker.body == HAND


@pytest.mark.asyncio
async def test_steps_handed_while_the_ticket_cannot_be_read_wait_for_it(desk: Desk) -> None:
    case, tracker = _case(), desk.tracker
    await desk(case, relink_key=KEY)
    tracker.fail = "Jira did not answer"
    answer = await desk(case, rewrite_with=STEPS)
    assert answer["error"] and any("not written" in note for note in answer["notes"])
    tracker.fail = ""
    assert (await desk(case))["steps_commented"] is True and len(tracker.comments) == 1
    # A case that closes before its plan went through owes nothing more.
    tracker.fail = "Jira did not answer"
    await desk(case, rewrite_with=["Reimage the host"])
    tracker.fail = ""
    case.state = "resolved"
    await desk(case)
    await desk(case)
    assert "undelivered_steps" not in _record(case)
    assert not any("Reimage the host" in text for text in tracker.comments)


@pytest.mark.asyncio
async def test_steps_with_no_ticket_say_so(desk: Desk) -> None:
    answer = await desk(_case(), rewrite_with=STEPS)
    assert answer["steps_rewritten"] is False and answer["steps_commented"] is False
    assert "steps: nothing written, the sync reached no ticket of the case" in answer["notes"]


@pytest.mark.asyncio
async def test_a_created_ticket_gets_its_steps_section_rewritten(desk: Desk) -> None:
    case, tracker = _case(), desk.tracker
    await _created(case, tracker, STEPS)
    answer = await desk(case, rewrite_with=["Reimage the host"])
    assert answer["steps_rewritten"] is True and answer["steps_commented"] is False
    assert tk.STEPS_REWRITTEN in " ".join(answer["notes"])
    assert "1. Reimage the host" in tracker.body and "Take a backup" not in tracker.body
    assert "web-1" in tracker.body and tracker.comments == []


@pytest.mark.asyncio
async def test_a_sync_with_steps_rewrites_its_own_section_of_a_shared_ticket(desk: Desk) -> None:
    first, second = _case(), _case("Patch curl on web-2", created_at=NOW + timedelta(minutes=1))
    tracker = desk.tracker
    await _created(first, tracker, STEPS)
    answer = await desk(second, first, relink_key=KEY, rewrite_with=["Upgrade curl to 8.11"])
    assert answer["steps_rewritten"] is True
    for case, other in ((first, second), (second, first)):
        await desk(case, other)
    _head, one, two = tracker.body.split(tk.SHARED_SECTION_PREFIX)
    assert "Take a backup" in one and "Upgrade curl to 8.11" in two and "Take a backup" not in two
    answer = await desk(second, first, rewrite_with=["Upgrade curl to 8.12"])
    _head, one, two = tracker.body.split(tk.SHARED_SECTION_PREFIX)
    assert answer["steps_rewritten"] is True and "Upgrade curl to 8.12" in two and "Take a backup" in one
    assert "8.11" not in tracker.body and tracker.comments == []
    # Edited by hand, the text stays and the new steps are one comment.
    edited = tracker.body = tracker.body + "\nThe window is Friday 22:00."
    answer = await desk(second, first, rewrite_with=["Upgrade curl to 8.13"])
    assert answer["steps_commented"] is True and tracker.body == edited and "8.13" in tracker.comments[0]


@pytest.mark.asyncio
async def test_the_answer_says_when_a_description_was_left_or_rewritten(desk: Desk) -> None:
    case, tracker = _case(), desk.tracker
    APPROVED[case.id] = STEPS
    await _created(case, tracker, STEPS)
    record = _record(case)
    for key in ("body_format", "body_digest"):
        record.pop(key)
    answer = await desk(case)
    assert any("description was rewritten" in note for note in answer["notes"])
    for key in ("body_format", "body_digest"):
        _record(case).pop(key)
    tracker.body += "\nStep 2 is declined."
    answer = await desk(case)
    assert any("left as it is" in note for note in answer["notes"]) and len(tracker.comments) == 1
    assert not any("left as it is" in note for note in (await desk(case))["notes"])


@pytest.mark.asyncio
async def test_the_comment_names_no_csv_the_ticket_does_not_have() -> None:
    case, tracker = _case(), Tracker()
    await _relink(case, tracker)
    lines, csv_text = tt.assets_block([tt.AssetFacts(f"host-{n:02}") for n in range(60)], base_url=BASE)
    assert csv_text and not any("CSV" in line for line in lines)
    db = cast(AsyncSession, Session(case))
    await tk.deliver_steps(db, case, tracker, SYNC, STEPS, base_url=BASE, now=NOW, asset_lines=lines)
    assert "CSV" not in tracker.comments[0] and "more assets, listed on the case (60 in all)." in tracker.comments[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["jira", "servicenow"])
async def test_the_comment_of_a_long_plan_fits_the_ticketing_system(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.assets import case_versions as ctem_case_versions

    async def _scope(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"names": [f"host-{n:04}.example.internal" for n in range(3000)], "more": 7}

    monkeypatch.setattr(ctem_case_versions, "ticket_scope", _scope)
    case, tracker = _case(), Tracker()
    monkeypatch.setattr(tracker, "provider", provider, raising=False)
    await _relink(case, tracker)
    steps = [f"step {n} " + "x" * 900 for n in range(30)]
    done = await tk.deliver_steps(cast(AsyncSession, Session(case)), case, tracker, SYNC, steps, now=NOW)
    comment = tracker.comments[0]
    assert done.commented and len(comment) <= contract.ticketing_provider(provider).description_limit
    assert "1. step 0" in comment and tk.STEPS_CUT_LINE in comment
    assert "host-0000" in comment and "the others are listed on the case" in comment
