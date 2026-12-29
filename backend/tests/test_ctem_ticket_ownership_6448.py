# SPDX-License-Identifier: Apache-2.0
"""#6448: a ticket sync never writes over what a person wrote.

- A ticket the sync did not create (relinked, adopted by URL, recorded by hand) keeps its description, title,
  priority, due date and status through pulls, failed reads, closures and reopenings, on the single-target and
  the routed path; its origin stays on the sync record. A closure or a reopening is one comment.
- A record that does not say who wrote the ticket proves nothing: the ticket itself must carry the sync's
  signature line and its stamp.
- A description the sync created and a person edited, or that lists steps the case does not hold, is left as it
  is with one comment; an untouched one is still rewritten.
- A ticket shared by several cases lists each case's own approved steps.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.github import ticketing as gh_tk
from app.integrations.providers.jira import ticketing as jira_tk
from app.integrations.providers.jira._common import adf_to_marked_text, markdown_to_adf
from app.integrations.providers.servicenow import ticketing as sn_tk
from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.cases import remediation_preconditions
from app.services.ctem.decisions import gate_order as ctem_gate_order
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.organization.profile import TicketingSync

NOW = datetime(2026, 12, 22, 8, 0, tzinfo=UTC)
BASE = "https://xtm.example"
SYNC = TicketingSync()
KEY = "ITS-7"
HAND = "Export the device list, then:\n1. Isolate the three laptops\n2. Reimage them\n\nDone when the owner signs off."
STEPS = ["Take a backup", "Patch OpenSSL to 3.0.15"]


class Tracker:
    """One ticketing system holding one ticket, every write to it kept."""

    provider = "jira"

    def __init__(self, body: str = HAND, *, labels: tuple[str, ...] = (), status: str = "open") -> None:
        self.title, self.priority, self.due = "Reimage the laptops", "Low", "2027-02-01"
        self.body, self.status, self.labels = body, status, list(labels)
        self.comments: list[str] = []
        self.writes: list[str] = []
        self.fail = ""

    def _check(self) -> None:
        if self.fail:
            raise tk.TicketingError(self.fail, fix="reconnect", fix_code="reconnect_jira")

    def _remote(self) -> tk.RemoteTicket:
        return tk.RemoteTicket(key=KEY, url=f"https://t/{KEY}", status=self.status, external_status=self.status)

    async def find_all(self, references: list[str], *, since: Any = None) -> list[Any]:
        named = {*self.labels, *ownership.references_in(self.body)}
        return [self._remote()] if named & set(references) else []

    async def create(self, draft: tk.TicketDraft) -> tk.RemoteTicket:
        self._check()
        self.title, self.body = draft.title, draft.description
        self.labels = list(draft.labels)
        return self._remote()

    async def update(self, key: str, draft: tk.TicketDraft, *, status: str | None = None) -> tk.RemoteTicket:
        self._check()
        self.writes.append(f"update:{status}")
        self.title, self.priority, self.due = draft.title, draft.priority, draft.due_date
        self.status = status or self.status
        return self._remote()

    async def rewrite_body(self, key: str, draft: tk.TicketDraft) -> None:
        self._check()
        self.writes.append("body")
        self.body = draft.description

    async def read_body(self, key: str) -> ownership.RemoteBody:
        self._check()
        return ownership.RemoteBody(self.body, any(label.startswith("xtm-ctem-") for label in self.labels))

    async def comment(self, key: str, text: str) -> None:
        self._check()
        self.comments.append(text)

    async def add_labels(self, key: str, labels: list[str]) -> None:
        self.labels += [label for label in labels if label not in self.labels]

    async def read_status(self, key: str) -> tk.RemoteTicket:
        self._check()
        return self._remote()

    def fields(self) -> tuple[str, ...]:
        return (self.title, self.body, self.priority, self.due, self.status)


class Session:
    """A session answering the shared-ticket read from *cases*, as PostgreSQL would."""

    def __init__(self, *cases: CtemCase) -> None:
        self.cases = cases

    def add(self, _row: object) -> None:
        pass

    async def commit(self) -> None:
        """#6871: the creation is committed before the tracker is called."""

    async def get(self, *_args: Any, **_options: Any) -> None:
        """#6871: the case is read again once the tracker answered."""

    async def execute(self, _statement: Any) -> Any:
        rows = [c for c in self.cases if c.state in OPEN_STATES and KEY in str(c.tickets)]
        return type("R", (), {"scalars": lambda self: type("S", (), {"all": lambda s: list(rows)})()})()


def _case(title: str = "Patch OpenSSL on web-1", **kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.UUID(int=1),
        vertical="cyber",
        title=title,
        remediation_kind="patch",
        keys=[],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        trigger_path="new_exposure",
        risk_scenario_ids=[],
        severity="P1",
        sla_due_at=NOW + timedelta(days=7),
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=True,
        resolution_kind=None,
        fixed_version=None,
        demo=False,
        created_at=NOW,
    )
    return CtemCase(**{**base, **kw})


APPROVED: dict[uuid.UUID, list[str]] = {}
#: The steps of a Mobilize decision whose answer approved nothing (#6637), by case.
UNAPPROVED: dict[uuid.UUID, list[str]] = {}


@pytest.fixture(autouse=True)
def _no_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import case_versions as ctem_case_versions

    async def _no_gate(*_a: Any, **_k: Any) -> bool:
        return False

    async def _scope(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"names": ["web-1", "web-2"], "more": 0}

    async def _empty(*_a: Any, **_k: Any) -> list[str]:
        return []

    async def _steps(_db: Any, case_id: Any) -> list[str]:
        return APPROVED.get(case_id, [])

    async def _unapproved(_db: Any, case_id: Any) -> list[str]:
        return UNAPPROVED.get(case_id, [])

    APPROVED.clear()
    UNAPPROVED.clear()
    monkeypatch.setattr(ctem_gate_order, "waits_on_gate", _no_gate)
    monkeypatch.setattr(ctem_case_versions, "ticket_scope", _scope)
    monkeypatch.setattr(remediation_preconditions, "remediation_preconditions", _empty)
    monkeypatch.setattr(tk, "approved_steps", _steps)
    monkeypatch.setattr(tk, "unapproved_steps", _unapproved)


Sync = Callable[[CtemCase, Tracker, datetime], Awaitable[tk.SyncOutcome]]
BEHAVIORS = tb.TicketBehaviors(
    default_behavior=tb.Behavior(
        id=tb.DEFAULT_ID, row_id=uuid.uuid4(), name="Default", is_default=True, integration="jira", project="ITS"
    )
)


@pytest.fixture(params=["single", "routed"])
def sync(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Sync:
    """One pass of the sync on a case, by the single-target step and by the routed one."""

    async def _facts(*_a: Any, **_k: Any) -> list[tt.AssetFacts]:
        return [tt.AssetFacts("web-1"), tt.AssetFacts("web-2")]

    monkeypatch.setattr(tt, "case_asset_facts", _facts)

    async def _run(case: CtemCase, tracker: Tracker, now: datetime) -> tk.SyncOutcome:
        async def _adapter(*_a: Any, **_k: Any) -> Tracker:
            return tracker

        monkeypatch.setattr(tk, "adapter_for", _adapter)
        db = cast(AsyncSession, Session(case))
        if request.param == "single":
            return await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=now)
        return await tk.sync_case_routed(db, case, BEHAVIORS, base_url=BASE, now=now)

    return _run


def _record(case: CtemCase) -> dict[str, Any]:
    ticket = tk.managed_ticket(case)
    assert ticket is not None
    return cast(dict[str, Any], ticket["sync"])


async def _relink(case: CtemCase, tracker: Tracker, *others: CtemCase) -> tk.SyncOutcome:
    db = cast(AsyncSession, Session(case, *others))
    return await tk.relink_ticket(
        db, case, cast(Any, tracker), SYNC, integration="jira", key=KEY, base_url=BASE, now=NOW, steps=STEPS
    )


async def _link(how: str, case: CtemCase, tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    if how == "relink":
        assert (await _relink(case, tracker)).action == "relinked"
    elif how == "recorded":
        case.tickets = [{"integration": "jira", "key": KEY, "url": None, "status": "open", "at": NOW.isoformat()}]
    else:

        async def _adapter(*_a: Any, **_k: Any) -> Tracker:
            return tracker

        monkeypatch.setattr(tk, "adapter_for", _adapter)
        db = cast(AsyncSession, Session(case))
        assert (await tk.adopt_case_ticket(db, case, BEHAVIORS, reference=KEY, now=NOW)).action == "adopted"
        tracker.comments.clear()


# --- A ticket the sync did not create ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["relink", "recorded", "adopt"])
async def test_a_linked_ticket_keeps_everything_a_person_wrote(
    how: str, sync: Sync, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, tracker = _case(), Tracker()
    before = tracker.fields()
    await _link(how, case, tracker, monkeypatch)
    for minutes in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
        assert ownership.origin_of(tk.managed_ticket(case)) == ownership.LINKED
    # A failed read keeps the marker too, and so does the pull that follows it.
    tracker.fail = "Jira did not answer"
    assert (await sync(case, tracker, NOW + timedelta(minutes=4))).error
    tracker.fail = ""
    await sync(case, tracker, NOW + timedelta(minutes=5))
    assert _record(case)["origin"] == ownership.LINKED and _record(case)["state"] == "in_sync"
    assert tracker.fields() == before and tracker.writes == [] and tracker.comments == []

    # The case closes: one comment, whatever the terminal states it goes through and the passes that follow.
    for minutes, state in enumerate(["resolved", "resolved", "accepted_risk", "accepted_risk"], 6):
        case.state = state
        assert not (await sync(case, tracker, NOW + timedelta(minutes=minutes))).error
    assert len(tracker.comments) == 1 and "is resolved" in tracker.comments[0]
    assert f"{BASE}/ctem/cases/{case.id}" in tracker.comments[0]
    # It opens again: one more comment, the ticket still as its owner left it.
    case.state = "remediating"
    for minutes in (11, 12):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
    assert len(tracker.comments) == 2 and "is open again" in tracker.comments[1]
    assert tracker.fields() == before and tracker.writes == []
    assert ownership.origin_of(tk.managed_ticket(case)) == ownership.LINKED


@pytest.mark.asyncio
async def test_a_failed_retest_on_a_ticket_its_owner_closed_is_one_comment(sync: Sync) -> None:
    case, tracker = _case(), Tracker()
    await _relink(case, tracker)
    tracker.status = "done"
    assert (await sync(case, tracker, NOW + timedelta(minutes=1))).retest_requested
    case.validations = [
        {"kind": "retest", "result": "failed", "outcome": "failed", "at": (NOW + timedelta(hours=1)).isoformat()}
    ]
    due = tk.needs_reopen(case, cast(dict[str, Any], tk.managed_ticket(case)))
    for hours in (2, 3):
        await sync(case, tracker, NOW + timedelta(hours=hours))
    assert due and len(tracker.comments) == 1 and "the re-test failed" in tracker.comments[0]
    assert tracker.status == "done" and tracker.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body_format", [None, tk.BODY_FORMAT])
async def test_a_record_that_lost_its_marker_proves_nothing(sync: Sync, body_format: str | None) -> None:
    """The records written before #6448: relinked, or recorded by hand and stripped at the first pull."""
    record = {"state": "in_sync", "provider": "jira", "correlation": "xtm-ctem-abc"}
    case = _case(
        tickets=[
            {
                "integration": "jira",
                "key": KEY,
                "status": "open",
                "at": NOW.isoformat(),
                "sync": {**record, **({"body_format": body_format} if body_format else {})},
            }
        ]
    )
    tracker = Tracker()
    before = tracker.fields()
    await sync(case, tracker, NOW)
    case.state = "resolved"
    await sync(case, tracker, NOW + timedelta(minutes=1))
    assert tracker.fields() == before and tracker.writes == [] and len(tracker.comments) == 1
    assert _record(case)["origin"] == ownership.LINKED


@pytest.mark.asyncio
async def test_a_ticket_the_old_rewrite_took_over_is_not_retitled_nor_closed(sync: Sync) -> None:
    """Its description carries the sync's signature since the overwrite; no label of the sync ever reached it."""
    case = _case()
    tracker = Tracker(tk.draft_of(case, SYNC, base_url=BASE, now=NOW, provider="jira").description)
    before = tracker.fields()
    await _relink(case, tracker)
    case.state = "resolved"
    await sync(case, tracker, NOW + timedelta(minutes=1))
    assert tracker.fields() == before and tracker.writes == []


@pytest.mark.asyncio
async def test_a_ticket_detached_then_linked_again_stays_its_owner_s(sync: Sync) -> None:
    case, tracker = _case(), Tracker()
    await _relink(case, tracker)
    await sync(case, tracker, NOW)
    tk.detach_managed_ticket(cast(AsyncSession, Session(case)), case, now=NOW, actor="person")
    await _relink(case, tracker)
    await sync(case, tracker, NOW + timedelta(minutes=1))
    assert tracker.body == HAND and tracker.writes == [] and _record(case)["origin"] == ownership.LINKED


@pytest.mark.asyncio
async def test_nothing_is_written_when_the_owner_cannot_be_read(sync: Sync, monkeypatch: pytest.MonkeyPatch) -> None:
    case, tracker = _case(), Tracker()

    async def _refused(key: str) -> ownership.RemoteBody:
        raise tk.TicketingError("Jira refused the read")

    monkeypatch.setattr(tracker, "read_body", _refused)
    await _relink(case, tracker)
    # #6871: a relink says whose the ticket is; a record written before it does not, and asks the ticket.
    assert _record(case).pop("origin") == ownership.LINKED
    await sync(case, tracker, NOW)
    case.state = "resolved"
    assert (await sync(case, tracker, NOW + timedelta(minutes=1))).error
    assert tracker.writes == [] and tracker.comments == [] and _record(case)["state"] == "error"


@pytest.mark.asyncio
async def test_a_sync_with_steps_leaves_a_linked_description_alone() -> None:
    case, tracker = _case(), Tracker()
    await _relink(case, tracker)
    done = await tk.deliver_steps(cast(AsyncSession, Session(case)), case, tracker, SYNC, STEPS, base_url=BASE, now=NOW)
    assert done.commented and not done.rewritten and tracker.body == HAND


@pytest.mark.asyncio
async def test_two_cases_on_a_person_s_ticket_never_render_it() -> None:
    first, second = _case(), _case("Patch curl on web-2", created_at=NOW + timedelta(minutes=1))
    tracker = Tracker()
    db = cast(AsyncSession, Session(first, second))
    for case in (first, second):
        await _relink(case, tracker)
    for case in (first, second, first):
        await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW)
    assert tracker.body == HAND and tracker.writes == []


@pytest.mark.asyncio
async def test_a_move_to_another_team_leaves_a_linked_ticket_open(monkeypatch: pytest.MonkeyPatch) -> None:
    case, tracker = _case(), Tracker()
    await _relink(case, tracker)

    async def _adapter(*_a: Any, **_k: Any) -> Tracker:
        return tracker

    monkeypatch.setattr(tk, "adapter_for", _adapter)
    ticket = cast(dict[str, Any], tk.managed_ticket(case))
    outcome = await tk._move_ticket(
        cast(AsyncSession, Session(case)), case, BEHAVIORS, ticket, to=["Infra"], links=["https://t/INFRA-1"], now=NOW
    )
    assert outcome.updated and tk.managed_ticket(case) is None
    assert tracker.writes == [] and tracker.status == "open" and "INFRA-1" in tracker.comments[0]


@pytest.mark.asyncio
async def test_a_linked_reopen_opens_a_ticket_of_the_sync_s_own() -> None:
    case, tracker = _case(), Tracker()
    await _relink(case, tracker)
    ticket = cast(dict[str, Any], tk.managed_ticket(case))
    ticket["status"] = "done"
    ticket["sync"]["closed_by_case"] = True
    await tk.push_case_state(
        cast(AsyncSession, Session(case)), case, cast(Any, tracker), TicketingSync(on_reopen="linked"), now=NOW
    )
    record = _record(case)
    assert record["origin"] == ownership.CREATED and record["body_digest"] == ownership.body_digest(tracker.body)


# --- A ticket the sync created ---------------------------------------------------------------


async def _created(case: CtemCase, tracker: Tracker, steps: list[str]) -> None:
    db = cast(AsyncSession, Session(case))
    await tk.ensure_ticket(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW, steps=steps)


def _old_body(case: CtemCase, *steps: str) -> str:
    """The body the sync wrote before #5688."""
    listed = ["Remediation steps (approved at Mobilize):", *(f"{n}. {s}" for n, s in enumerate(steps, 1))]
    return "\n".join(
        [
            "Why:",
            f"CTEM case: {case.title}",
            "Severity: P1",
            "Trigger: new_exposure",
            "Due (SLA): 2026-12-29",
            "Evidence:",
            "Affected assets: web-1, web-2 (+3 more)",
            f"Case and loop trace: {BASE}/xtm-one/ctem/cases/{case.id}",
            "Steps:",
            *(listed if steps else []),
            "Fix: patch",
            "Done when:",
            tk.DONE_WHEN_LINE,
            f"Correlation: {tk.correlation_of(case)} (keep it: XTM One finds this ticket by it)",
        ]
    )


def _legacy(case: CtemCase) -> None:
    case.tickets = [
        {
            "integration": "jira",
            "key": KEY,
            "status": "open",
            "at": NOW.isoformat(),
            "sync": {"state": "in_sync", "provider": "jira", "correlation": tk.correlation_of(case)},
        }
    ]


@pytest.mark.asyncio
async def test_an_old_format_ticket_is_still_rewritten_once(sync: Sync) -> None:
    case = _case()
    APPROVED[case.id] = STEPS
    _legacy(case)
    tracker = Tracker(_old_body(case, *STEPS), labels=("xtm-ctem", tk.correlation_of(case)))
    for minutes in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
    assert tracker.writes == ["body"] and tk.WHY_HEADING in tracker.body and "2. Patch OpenSSL" in tracker.body
    assert _record(case)["origin"] == ownership.CREATED and tracker.comments == []


@pytest.mark.asyncio
@pytest.mark.parametrize("line", ["3. Restart the workers", "Step 2 is declined and out of scope"])
async def test_an_old_ticket_holding_more_than_the_case_knows_keeps_it(sync: Sync, line: str) -> None:
    case = _case()
    APPROVED[case.id] = STEPS
    _legacy(case)
    body = _old_body(case, *STEPS).replace("Fix: patch", f"{line}\nFix: patch")
    tracker = Tracker(body, labels=("xtm-ctem", tk.correlation_of(case)))
    for minutes in range(3):
        await sync(case, tracker, NOW + timedelta(minutes=minutes))
    assert tracker.body == body and tracker.writes == []
    assert len(tracker.comments) == 1 and ownership.KEPT_DROPS in tracker.comments[0]
    # #6608: the plan did not change, so the comment does not list it again.
    assert "Patch OpenSSL to" not in tracker.comments[0] and f"/ctem/cases/{case.id}" in tracker.comments[0]


@pytest.mark.asyncio
async def test_a_description_edited_by_hand_stays_and_the_new_plan_is_one_comment(sync: Sync) -> None:
    case, tracker = _case(), Tracker()
    await _created(case, tracker, STEPS)
    db = cast(AsyncSession, Session(case))
    assert _record(case)["origin"] == ownership.CREATED
    # Untouched, the plan is rewritten in place.
    done = await tk.deliver_steps(db, case, tracker, SYNC, ["Take a snapshot"], base_url=BASE, now=NOW)
    assert done.rewritten and "1. Take a snapshot" in tracker.body and "Take a backup" not in tracker.body
    edited = tracker.body = tracker.body.replace("Take a snapshot", "~~Take a snapshot~~ declined")
    await sync(case, tracker, NOW + timedelta(minutes=1))
    for _again in range(2):
        done = await tk.deliver_steps(db, case, tracker, SYNC, STEPS, base_url=BASE, now=NOW)
        assert not done.rewritten and ownership.KEPT_EDITED in done.note and "comment" in done.note
        await sync(case, tracker, NOW + timedelta(minutes=2))
    assert tracker.body == edited and len(tracker.comments) == 1
    assert "1. Take a backup" in tracker.comments[0] and f"/ctem/cases/{case.id}" in tracker.comments[0]
    # It is still the sync's ticket: a closure closes it, its text kept.
    case.state = "resolved"
    await sync(case, tracker, NOW + timedelta(minutes=3))
    assert tracker.status == "done" and tracker.body == edited


@pytest.mark.asyncio
@pytest.mark.parametrize("digest", [True, False])
async def test_a_second_case_on_a_created_ticket_gives_each_section_its_own_steps(digest: bool) -> None:
    first, second = _case(), _case("Patch curl on web-2", created_at=NOW + timedelta(minutes=1))
    APPROVED[second.id] = ["Upgrade curl to 8.11"]
    tracker, db = Tracker(), cast(AsyncSession, Session(first, second))
    await _created(first, tracker, STEPS)
    if not digest:
        # A ticket opened before #6448.
        for key in ("body_digest", "origin"):
            _record(first).pop(key)
        tracker.labels.append(tk.correlation_of(first))
    # #6871: the record of the first case says whose it is; one too old to say it lets the ticket answer.
    await _relink(second, tracker, first)
    assert _record(second)["origin"] == ownership.CREATED
    for case in (second, first):
        await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW)
    assert tracker.writes == ["update:None", "body"] and tracker.comments == []
    head, one, two = tracker.body.split(tk.SHARED_SECTION_PREFIX)
    assert "2 XTM One CTEM cases" in head
    assert all(step in one and step not in two for step in STEPS)
    assert "Upgrade curl to 8.11" in two and "Upgrade curl to 8.11" not in one
    assert _record(first)["body_digest"] == _record(second)["body_digest"] == ownership.body_digest(tracker.body)


@pytest.mark.asyncio
async def test_a_shared_ticket_edited_by_hand_is_left_with_one_comment() -> None:
    first, second = _case(), _case("Patch curl on web-2", created_at=NOW + timedelta(minutes=1))
    tracker, db = Tracker(), cast(AsyncSession, Session(first, second))
    await _created(first, tracker, STEPS)
    edited = tracker.body = tracker.body + "\nThe window is Friday 22:00."
    await _relink(second, tracker, first)
    for case in (second, first, second):
        await tk.sync_case(db, case, cast(Any, tracker), SYNC, integration="jira", base_url=BASE, now=NOW)
    assert tracker.body == edited and tracker.writes == [] and len(tracker.comments) == 1
    assert tracker.labels == ["xtm-ctem"]


def test_the_steps_of_every_section_share_the_room_of_the_description() -> None:
    cases = [_case(f"Case {n}", created_at=NOW + timedelta(minutes=n)) for n in range(3)]
    plans = {c.id: [f"step {n} " + "x" * 600 for n in range(20)] for c in cases}
    draft = tk.shared_draft(
        cases, SYNC, correlation="xtm-ctem-abc", provider="jira", base_url=BASE, now=NOW, plans=plans
    )
    assert len(draft.description) <= contract.ticketing_provider("jira").description_limit
    sections = draft.description.split(tk.SHARED_SECTION_PREFIX)[1:]
    assert len(sections) == 3 and all("1. step 0" in s and "## Done when" in s for s in sections)
    # A tracker with little room still names every case, whole.
    small = tk.shared_draft(cases, SYNC, correlation="xtm-ctem-abc", provider="servicenow", now=NOW, plans=plans)
    assert len(small.description) <= contract.ticketing_provider("servicenow").description_limit
    assert small.description.count(tk.SHARED_SECTION_PREFIX) == 3 and "(cut:" not in small.description


# --- The rules and the adapters ---------------------------------------------------------------


@pytest.mark.parametrize("provider", ["jira", "servicenow", "github"])
def test_the_sync_s_own_body_drops_nothing_and_proves_itself_on_every_tracker(provider: str) -> None:
    case = _case("[CVE-2026-1] Patch OpenSSL", remediation_kind="course_of_action", fixed_version="3.0.15")
    lines, _csv = tt.assets_block([tt.AssetFacts("web-1", owner_label="Ops", asset_id="a1")] * 60, base_url=BASE)
    draft = tk.draft_of(case, SYNC, provider=provider, base_url=BASE, now=NOW, steps=STEPS)
    draft = tk.targeted_draft(case, draft, target="infra", asset_lines=lines)
    held = draft.description
    if provider == "jira":
        held = adf_to_marked_text(markdown_to_adf(held))
    elif provider == "servicenow":
        held = contract.markdown_to_plain(held)
    new = f"{draft.description}\n{contract.markdown_to_plain(draft.description)}"
    assert ownership.dropped_lines(held, new) == []
    assert ownership.proves_created(ownership.RemoteBody(held, True))
    assert not ownership.proves_created(ownership.RemoteBody(held, False))
    assert not ownership.proves_created(ownership.RemoteBody(HAND, True))
    # Without its steps, the new text would drop them: named, in order.
    bare = replace(draft, description=tk.draft_of(case, SYNC, provider=provider, base_url=BASE, now=NOW).description)
    assert [s for line in ownership.dropped_lines(held, bare.description) for s in STEPS if s in line] == STEPS


def test_a_jira_text_keeps_what_a_person_can_change() -> None:
    doc = markdown_to_adf("## Steps\n\n1. Take a **backup**\n2. Patch [web-1](https://x.example/1)")
    text = adf_to_marked_text(doc)
    assert "1. Take a **backup**\n2. Patch [web-1](https://x.example/1)" in text
    # Jira splitting one text in two changes nothing.
    item = doc["content"][1]["content"][0]["content"][0]["content"]
    item[0:1] = [{"type": "text", "text": "Take "}, {"type": "text", "text": "a "}]
    assert adf_to_marked_text(doc) == text
    # A struck step, a coloured one or an added image does.
    struck = markdown_to_adf("Take a backup")
    plain = adf_to_marked_text(struck)
    struck["content"][0]["content"][0]["marks"] = [{"type": "strike"}]
    assert adf_to_marked_text(struck) == "~~Take a backup~~\n" != plain
    struck["content"].append({"type": "mediaSingle", "content": [{"type": "media", "attrs": {"id": "f1"}}]})
    assert "[media f1]" in adf_to_marked_text(struck)


@pytest.mark.asyncio
async def test_each_adapter_reads_the_body_and_the_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    answers: dict[str, Any] = {
        "jira": {"fields": {"description": markdown_to_adf("Hello"), "labels": ["xtm-ctem-abc"]}},
        "servicenow": [{"sys_id": "1", "description": "Hello", "correlation_id": "xtm-ctem-abc"}],
        "github": {"body": "Hello", "labels": [{"name": "xtm-ctem"}]},
    }
    adapters: dict[str, Any] = {
        "jira": jira_tk.JiraAdapter("https://jira.example", {}, "ITS"),
        "servicenow": sn_tk.ServiceNowAdapter("https://sn.example", {}, "incident"),
        "github": gh_tk.GitHubIssuesAdapter("token", "acme/app"),
    }
    for name, adapter in adapters.items():

        async def _call(*_a: Any, _name: str = name, **_k: Any) -> Any:
            return answers[_name]

        monkeypatch.setattr(adapter, "_call", _call)
        body = await adapter.read_body("acme/app#1")
        # The bare xtm-ctem label is no stamp: only a correlation is.
        assert body.text.strip() == "Hello" and body.stamped is (name != "github")
    answers["servicenow"] = []
    with pytest.raises(tk.TicketingError):
        await adapters["servicenow"].read_body("INC1")
