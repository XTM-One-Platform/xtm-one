# SPDX-License-Identifier: Apache-2.0
"""#6870: a ticket never loses an approved step, an asset or a case link without saying so.

- Steps are kept whole. Each tracker declares what its description and its comments hold, the one cut is the ticket's
  own and is said on it, on the three trackers.
- An asset CSV that does not fit is cut at the end of a row and says how many assets it leaves out.
- A shared description leaves out whole sections, never the link of a case.
- A detach, from the agent tool and from the case page, keeps the links of the cases left.
- A ticket written before is corrected once, with no comment, while its text is the sync's own.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import ctem_cases as api
from app.core.config import settings
from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_publish
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from tests import test_ctem_ticket_leave_shared_6692 as shared
from tests.test_ctem_case_tools import env  # noqa: F401
from tests.test_ctem_ticket_edited_parts_6865 import World, _pass
from tests.test_ctem_ticket_leave_shared_6692 import world  # noqa: F401
from tests.test_ctem_ticket_ownership_6448 import (  # noqa: F401
    APPROVED,
    BASE,
    NOW,
    SYNC,
    Session,
    Tracker,
    _case,
    _no_reads,
    _record,
    _relink,
)

ROLLBACK = "Roll back: restore the saved configuration"
#: Nine steps, 4,000 characters before the last one: the plan of the issue.
PLAN = [*(f"Step {n} " + "configure " * 50 + "end" for n in range(8)), ROLLBACK]
#: One step longer than the former cut, its rollback at the end.
LONG = ["Take a backup", "Change the network " + "carefully " * 110 + ROLLBACK]
PROVIDERS = pytest.mark.parametrize("provider", ["github", "servicenow", "jira"])


def _description(provider: str, steps: list[str], **kw: Any) -> str:
    return tk.draft_of(_case(), SYNC, provider=provider, steps=tk.clean_steps(steps), base_url=BASE, **kw).description


# --- What a new ticket holds -------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["github", "jira"])
@pytest.mark.parametrize("plan", [PLAN, LONG, [f"Step {n}" for n in range(45)]])
def test_a_plan_is_written_whole(provider: str, plan: list[str]) -> None:
    text = _description(provider, plan)
    assert all(f"{n}. {step}" in text.split("\n") for n, step in enumerate(plan, 1))
    assert tk.STEPS_CUT_LINE not in text


@PROVIDERS
@pytest.mark.parametrize("steps", [["x" * 70_000], [f"Step {n} " + "y" * 900 for n in range(90)]])
def test_past_the_limit_of_the_tracker_the_ticket_says_it(provider: str, steps: list[str]) -> None:
    text = _description(provider, steps)
    assert len(text) <= contract.ticketing_provider(provider).description_limit
    assert tk.STEPS_CUT_LINE in text.split("\n") and "/ctem/cases/" in text


def test_the_steps_leave_room_for_the_assets_of_a_team() -> None:
    case, lines = _case(), [tk.ASSETS_SECTION_HEADING, "", *(f"- server-{n}" for n in range(60))]
    draft = tk.draft_of(
        case, SYNC, provider="servicenow", steps=PLAN, base_url=BASE, reserved=tk._room_of("infra", lines)
    )
    text = tk.targeted_draft(case, draft, target="infra", asset_lines=lines).description
    assert len(text) <= 4000 and "server-59" in text and tk.STEPS_CUT_LINE in text and "/ctem/cases/" in text


@pytest.mark.asyncio
@PROVIDERS
async def test_an_asset_csv_is_cut_at_a_row_and_says_what_it_leaves_out(provider: str) -> None:
    tracker = Tracker()
    cast(Any, tracker).provider = provider
    # No tracker takes the file today: each gets the comment, cut in one place.
    assert not hasattr(World(provider).adapter, "attach")
    link = f"{BASE}/ctem/cases/1"
    text = tt.assets_csv([tt.AssetFacts(f"asset, {n:05d}") for n in range(5000)])
    await tk.attach_assets(tracker, "ITS-7", text, now=NOW, link=link)
    (comment,) = tracker.comments
    assert len(comment) <= contract.ticketing_provider(provider).comment_limit
    rows = comment.split("```\n", 1)[1].split("```")[0].splitlines()
    assert rows == text.splitlines()[: len(rows)] and len(rows) > 50
    assert f"{5001 - len(rows)} more assets did not fit in this comment: they are [on the case]({link})." in comment


@PROVIDERS
def test_a_shared_ticket_keeps_the_link_of_every_case(provider: str) -> None:
    cases = [_case(f"Patch [server] {n} " + "of the group " * 14, created_at=NOW + timedelta(n)) for n in range(21)]
    plans = {case.id: ["z" * 9000] for case in cases}
    text = tk.shared_draft(
        cases, SYNC, correlation="xtm-ctem-1", base_url=BASE, provider=provider, plans=plans, now=NOW
    ).description
    assert len(text) <= contract.ticketing_provider(provider).description_limit
    assert all(f"({BASE}/ctem/cases/{case.id})" in text for case in cases)
    lines = text.split("\n")
    assert (tk.SECTIONS_CUT_LINE in lines) is (provider == "servicenow")
    # A section is whole or absent.
    headings = [line for line in lines if line in ("### Why", "### Steps", "### Done when", "### Links")]
    assert headings == ["### Why", "### Steps", "### Done when", "### Links"] * (len(headings) // 4)


# --- A detach ----------------------------------------------------------------------------------


class Db(shared.Session):
    """The session of the shared cases, for a caller that also reads other rows."""

    commits = 0

    async def commit(self) -> None:
        self.commits += 1

    async def get(self, _model: Any, _id: Any) -> Any:
        return SimpleNamespace(ctem_vertical=None)

    async def scalars(self, _query: Any) -> list[Any]:
        return []

    async def execute(self, statement: Any) -> Any:
        if any(isinstance(v, str) and v.startswith('"ITS-') for v in statement.compile().params.values()):
            return await super().execute(statement)
        return SimpleNamespace(scalars=lambda: [], first=lambda: None)


async def _detach_by_tool(world: shared.World, env: Any, monkeypatch: pytest.MonkeyPatch, case: CtemCase) -> None:  # noqa: F811
    @asynccontextmanager
    async def _session() -> AsyncIterator[Any]:
        yield Db(world.cases)

    env.case = case
    monkeypatch.setattr("app.core.database.async_session", _session)
    answer = await env.call("sync_ctem_case_ticket", case_id=str(case.id), detach=True)
    assert json.loads(answer)["action"] == "detached", answer


async def _detach_by_page(world: shared.World, env: Any, monkeypatch: pytest.MonkeyPatch, case: CtemCase) -> None:  # noqa: F811
    async def _visible(*_a: Any, **_k: Any) -> Any:
        return (case, [], None), {"id": str(case.id)}

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(api, "visible_case", _visible)
    monkeypatch.setattr(api, "require_acts_on", _none)
    monkeypatch.setattr(case_publish, "publish_pending", _none)
    user = SimpleNamespace(id=case.id, is_admin=False, ctem_vertical=None)
    await api.detach_ctem_case_ticket(case.id, None, cast(Any, Db(world.cases)), cast(Any, user))


@pytest.mark.asyncio
@pytest.mark.parametrize("detach", [_detach_by_tool, _detach_by_page])
async def test_a_detach_keeps_the_links_of_the_cases_left(
    world: shared.World,  # noqa: F811
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    detach: Any,
) -> None:
    monkeypatch.setattr(settings, "frontend_url", BASE)
    a, b, c = world.cases
    await shared._share(world)
    await detach(world, env, monkeypatch, a)
    for case in (b, c):
        assert world.issue.body.count(f"/ctem/cases/{case.id}") == 2
        assert f"({BASE}/ctem/cases/{case.id})" in world.issue.comments[-1]
    await detach(world, env, monkeypatch, b)
    assert tk.LINKS_HEADING in world.issue.body.split("\n")
    assert world.issue.body.count(f"/ctem/cases/{c.id}") == 1
    assert f"({BASE}/ctem/cases/{c.id})" in world.issue.comments[-1]


# --- Tickets written before --------------------------------------------------------------------


async def _written_before(what: str, provider: str, monkeypatch: pytest.MonkeyPatch) -> tuple[CtemCase, World, str]:
    """A ticket of an earlier release, and what it lacks."""
    case, tracker = _case(), World(provider)
    plan = PLAN if what == "the steps" else LONG
    base = "" if what == "the link" else BASE
    db = cast(AsyncSession, Session(case))
    with monkeypatch.context() as patch:
        if what == "the steps":
            patch.setattr(contract.ticketing_provider(provider), "description_limit", 4000)
        await tk.ensure_ticket(
            db,
            case,
            tracker.adapter,
            SYNC,
            integration="jira",
            base_url=base,
            now=NOW,
            steps=plan if what == "the link" else tk._as_cut_before(plan),
        )
    _record(case).pop("whole_check")
    APPROVED[case.id] = plan
    tracker.adapter.sent.clear()
    lacks = f"/ctem/cases/{case.id}" if what == "the link" else ROLLBACK
    assert lacks not in await tracker.text()
    return case, tracker, lacks


BEFORE = pytest.mark.parametrize(
    ("what", "provider"),
    [
        ("the steps", "github"),
        *((what, p) for what in ("the end of a step", "the link") for p in ("github", "servicenow", "jira")),
    ],
)


@pytest.mark.asyncio
@BEFORE
async def test_a_ticket_written_before_is_corrected_once(
    what: str, provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, tracker, lacks = await _written_before(what, provider, monkeypatch)
    for minutes in (1, 2, 3):
        assert not (await _pass(case, tracker, minutes)).error
    text = await tracker.text()
    assert lacks in text and f"/ctem/cases/{case.id}" in text and tk.STEPS_CUT_LINE not in text
    (write,) = tracker.writes()
    assert "comment" not in write and "work_notes" not in write
    assert _record(case)["state"] == "in_sync" and _record(case)["plan_steps"] == APPROVED[case.id]


@pytest.mark.asyncio
@BEFORE
async def test_a_line_a_person_changed_keeps_the_whole_text(
    what: str, provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, tracker, _lacks = await _written_before(what, provider, monkeypatch)
    tracker.edit("Step 0" if what == "the steps" else "Take a backup", "Call Ana")
    before = tracker.raw
    for minutes in (1, 2):
        await _pass(case, tracker, minutes)
    assert tracker.raw == before and tracker.writes() == []


@pytest.mark.asyncio
async def test_a_cut_step_no_decision_completes_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    case, tracker, lacks = await _written_before("the end of a step", "jira", monkeypatch)
    APPROVED[case.id] = ["Another plan"]
    before = tracker.raw
    await _pass(case, tracker, 1)
    assert tracker.raw == before and tracker.writes() == [] and lacks not in await tracker.text()


@pytest.mark.asyncio
async def test_the_steps_of_a_ticket_that_never_recorded_them_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    case, tracker, lacks = await _written_before("the end of a step", "github", monkeypatch)
    _record(case).pop("plan_steps")
    await _pass(case, tracker, 1)
    assert lacks in await tracker.text() and "Take a backup" in await tracker.text() and len(tracker.writes()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["done", "cancelled"])
async def test_a_closed_ticket_written_before_stays(status: str, monkeypatch: pytest.MonkeyPatch) -> None:
    case, tracker, _lacks = await _written_before("the link", "jira", monkeypatch)
    ticket = cast(dict[str, Any], tk.managed_ticket(case))
    case.tickets = [{**ticket, "status": status}]
    db = cast(AsyncSession, Session(case))
    answer = await tk.follow_description(db, case, tracker.adapter, SYNC, now=NOW, base_url=BASE)
    assert answer == ("", []) and tracker.writes() == []


@pytest.mark.asyncio
async def test_the_correction_waits_for_the_next_pass_when_this_one_wrote_enough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case, tracker, lacks = await _written_before("the link", "jira", monkeypatch)
    db = cast(AsyncSession, Session(case))
    for left, state in ((0, "out_of_date"), (1, "in_sync")):
        budget = tk.DescriptionBudget(left=left)
        await tk.sync_case(db, case, tracker.adapter, SYNC, integration="jira", base_url=BASE, now=NOW, budget=budget)
        assert (lacks in await tracker.text()) is bool(left) and _record(case)["state"] == state
    assert len(tracker.writes()) == 1


@pytest.mark.asyncio
async def test_a_shared_ticket_that_lost_its_links_gets_them_back_once(world: shared.World) -> None:  # noqa: F811
    a, b, c = world.cases
    await shared._share(world)
    # The detach of an earlier release: no base URL reached the rendering.
    current = cast(dict[str, Any], tk.managed_ticket(a))
    tk.detach_managed_ticket(world.db, a, now=NOW, actor="agent", reason="")
    await tk.leave_shared_ticket(world.db, a, current, world.its, SYNC, [b, c], reason="detached", now=NOW)
    for case in (b, c):
        _record(case).pop("whole_check")
    assert "/ctem/cases/" not in world.issue.body
    said = len(world.issue.comments)
    await world.others_stay(b, c)
    assert all(world.issue.body.count(f"/ctem/cases/{case.id}") == 2 for case in (b, c))
    first = world.issue.body
    await world.others_stay(b, c)
    assert world.issue.body == first and len(world.issue.comments) == said


# --- A plan already said -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_linked_ticket_does_not_get_its_steps_a_second_time() -> None:
    case, tracker = _case(), Tracker()
    await _relink(case, tracker)
    tracker.comments.clear()
    APPROVED[case.id] = LONG
    # What the earlier release recorded when it said the plan: the digest of the plan as it cut it.
    _record(case)["comment_plan"] = ownership.body_digest("\n".join(tk._as_cut_before(LONG)))
    db = cast(AsyncSession, Session(case))

    async def _hand(steps: list[str]) -> tk.StepsDelivery:
        return await tk.deliver_steps(db, case, tracker, SYNC, steps, base_url=BASE, now=NOW)

    before = tracker.fields()
    for _again in range(2):
        assert not (await _hand(LONG)).commented and tracker.comments == []
    # Known whole from now on: a change past the former cut is another plan.
    assert (await _hand([LONG[0], LONG[1] + ", then call Ana"])).commented
    assert len(tracker.comments) == 1 and "then call Ana" in tracker.comments[0]
    assert tracker.fields() == before and tracker.writes == []


@pytest.mark.asyncio
async def test_a_plan_refused_before_is_handed_over_whole() -> None:
    case, tracker = _case(), Tracker()
    await _relink(case, tracker)
    tracker.comments.clear()
    APPROVED[case.id] = LONG
    _record(case)["undelivered_steps"] = tk._as_cut_before(LONG)
    db = cast(AsyncSession, Session(case))
    await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW)
    assert len(tracker.comments) == 1 and ROLLBACK in tracker.comments[0]
