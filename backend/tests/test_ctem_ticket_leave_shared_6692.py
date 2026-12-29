# SPDX-License-Identifier: Apache-2.0
"""#6692: a case that leaves a ticket other open cases follow comes off it cleanly, whatever makes it leave.

- Detach, recreate, relink with ``replace``, adoption, move (a person's or the routing's) and closure take the
  case off the ticket: a comment, its label and its text gone, the ticket open and in sync for the others.
- The ticket's reference moves to the oldest remaining case when it was the leaving case's.
- A line a person wrote, outside the sections or inside one, keeps the description as it is.
- Linking a case to a ticket other open cases follow names those cases.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import unquote

import pytest

from app.integrations.providers.github import ticketing as gh_tk
from app.integrations.providers.jira import ticketing as jira_tk
from app.integrations.providers.jira._common import adf_to_marked_text, markdown_to_adf
from app.integrations.providers.servicenow import ticketing as sn_tk
from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.cases import remediation_preconditions
from app.services.ctem.decisions import gate_order as ctem_gate_order
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticket_state
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.organization import profile as oc
from app.services.organization.profile import TicketingSync

NOW = datetime(2026, 12, 26, 11, 0, tzinfo=UTC)
BASE = "https://xtm.example"
SYNC = TicketingSync()
ORG = uuid.UUID(int=6692)
SHARED = "ITS-1"
STEPS = {"A": "Install build 4.8.1 on alpha", "B": "Close port 8443 on beta", "C": "Upgrade gamma to 9.2"}


@dataclass
class Issue:
    title: str = ""
    body: str = ""
    labels: list[str] = field(default_factory=list)
    status: str = "open"
    comments: list[str] = field(default_factory=list)


class Tracker:
    """A Jira-like tracker: several issues, the description read back as Jira's rich text gives it."""

    provider = "jira"

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.issues: dict[str, Issue] = {}
        self.refuse_create = False
        self.refuse_marks = False

    def _remote(self, key: str) -> tk.RemoteTicket:
        if key not in self.issues:
            raise tk.TicketingError(f"{key} does not exist")
        status = self.issues[key].status
        return tk.RemoteTicket(key=key, url=f"https://t/{key}", status=status, external_status=status)

    async def find_all(self, references: list[str], *, since: Any = None) -> list[Any]:
        wanted = set(references)
        return [
            self._remote(key)
            for key, issue in self.issues.items()
            if wanted & {*issue.labels, *ownership.references_in(adf_to_marked_text(markdown_to_adf(issue.body)))}
        ]

    async def create(self, draft: tk.TicketDraft) -> tk.RemoteTicket:
        if self.refuse_create:
            raise tk.TicketingError("the tracker refused the ticket")
        key = f"{self.prefix}-{len(self.issues) + 1}"
        self.issues[key] = Issue(draft.title, draft.description, list(draft.labels))
        return self._remote(key)

    async def update(self, key: str, draft: tk.TicketDraft, *, status: str | None = None) -> tk.RemoteTicket:
        self.issues[key].title = draft.title
        self.issues[key].status = status or self.issues[key].status
        return self._remote(key)

    async def rewrite_body(self, key: str, draft: tk.TicketDraft) -> None:
        self.issues[key].body = draft.description

    async def read_body(self, key: str) -> ownership.RemoteBody:
        issue = self.issues[key]
        stamped = any(label.startswith("xtm-ctem-") for label in issue.labels)
        return ownership.RemoteBody(adf_to_marked_text(markdown_to_adf(issue.body)), stamped)

    async def body_untouched(self, key: str) -> bool:
        return False

    async def comment(self, key: str, text: str) -> None:
        self.issues[key].comments.append(text)

    async def add_labels(self, key: str, labels: list[str]) -> None:
        held = self.issues[key].labels
        held += [label for label in labels if label not in held]

    async def release_marks(self, key: str, left: list[str], reference: str) -> None:
        if self.refuse_marks:
            raise tk.TicketingError("the tracker refused the labels")
        self.issues[key].labels = [label for label in self.issues[key].labels if label not in left]

    async def read_status(self, key: str) -> tk.RemoteTicket:
        return self._remote(key)


class Session:
    """Answers the two ticket reads as PostgreSQL would: the cases naming a key, open ones only when asked."""

    def __init__(self, cases: list[CtemCase]) -> None:
        self.cases = cases
        self.added: list[Any] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        """#6871: the creation is committed before the tracker is called."""

    async def get(self, *_args: Any, **_options: Any) -> None:
        """#6871: the case is read again once the tracker answered."""

    async def execute(self, statement: Any) -> Any:
        sql = statement.compile()
        key = next(v for v in sql.params.values() if isinstance(v, str) and v.startswith('"')).strip('"')
        key = re.sub(r"/([/%_])", r"\1", key)  # LIKE ... ESCAPE '/'
        only_open = "ctem_cases.state IN" in str(sql)
        rows = [
            c
            for c in self.cases
            if any(t.get("key") == key for t in c.tickets) and (not only_open or c.state in OPEN_STATES)
        ]
        return type("R", (), {"scalars": lambda self: type("S", (), {"all": lambda s: list(rows)})()})()


def _team(slug: str, group: str) -> tb.Behavior:
    return tb.Behavior(
        id=slug,
        row_id=uuid.uuid4(),
        name=slug.title(),
        is_default=False,
        owner_group=group,
        integration=f"int-{slug}",
        project=slug.upper(),
        sync=SYNC,
    )


BEHAVIORS = tb.TicketBehaviors(
    default_behavior=tb.Behavior(
        id=tb.DEFAULT_ID,
        row_id=uuid.uuid4(),
        name="Default",
        is_default=True,
        integration="int-default",
        project="ITS",
        sync=SYNC,
    ),
    teams=(_team("infra", "g-infra"),),
)


@dataclass
class World:
    cases: list[CtemCase]
    db: Any
    its: Tracker
    infra: Tracker
    facts: list[tt.AssetFacts]

    @property
    def issue(self) -> Issue:
        return self.its.issues[SHARED]

    async def one(self, case: CtemCase, **asked: Any) -> dict[str, Any]:
        return await tk.sync_one(self.db, case, base_url=BASE, now=NOW, by_person=True, **asked)

    async def pull(self, case: CtemCase, now: datetime = NOW) -> tk.SyncOutcome:
        return await tk.sync_case(
            self.db, case, cast(Any, self.its), SYNC, integration="int-default", base_url=BASE, now=now
        )

    async def others_stay(self, *cases: CtemCase, key: str = SHARED) -> None:
        """The ticket is open, and each of *cases* still follows it in sync after its next pass."""
        for case in cases:
            assert not (await self.pull(case)).error
            ticket = tk.managed_ticket(case)
            assert ticket is not None and ticket["key"] == key and ticket["sync"]["state"] == "in_sync"
        assert self.its.issues[key].status == "open"


def _case(name: str, minutes: int) -> CtemCase:
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"Patch the {name} servers",
        remediation_kind="patch",
        keys=[],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        trigger_path="new_exposure",
        risk_scenario_ids=[],
        severity="P2",
        sla_due_at=None,
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=True,
        resolution_kind=None,
        fixed_version=None,
        demo=False,
    )
    case.created_at = NOW - timedelta(days=1) + timedelta(minutes=minutes)
    return case


def _record(case: CtemCase) -> dict[str, Any]:
    ticket = tk.managed_ticket(case)
    assert ticket is not None
    return cast(dict[str, Any], ticket["sync"])


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    from app.services.ctem.assets import case_versions as ctem_case_versions

    cases = [_case(name, n) for n, name in enumerate("ABC")]
    made = World(cases, Session(cases), Tracker("ITS"), Tracker("INFRA"), [])
    plans = {case.id: [STEPS[name]] for case, name in zip(cases, "ABC", strict=True)}

    async def _adapter(_db: Any, *, target: Any = None, repository: str = "") -> Any:
        return {tb.DEFAULT_ID: made.its, "infra": made.infra}[target.id]

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    async def _empty(*_a: Any, **_k: Any) -> list[str]:
        return []

    async def _steps(_db: Any, case_id: Any) -> list[str]:
        return plans.get(case_id, [])

    async def _facts(*_a: Any, **_k: Any) -> list[tt.AssetFacts]:
        return list(made.facts)

    async def _version(*_a: Any, **_k: Any) -> Any:
        return type("V", (), {"organization_id": ORG})()

    async def _load(*_a: Any, **_k: Any) -> tb.TicketBehaviors:
        return BEHAVIORS

    monkeypatch.setattr(ctem_gate_order, "waits_on_gate", _no)
    monkeypatch.setattr(ctem_case_versions, "ticket_scope", _none)
    monkeypatch.setattr(remediation_preconditions, "remediation_preconditions", _empty)
    monkeypatch.setattr(tk, "approved_steps", _steps)
    monkeypatch.setattr(tk, "unapproved_steps", _empty)
    monkeypatch.setattr(tk, "policy_refusal", _none)
    monkeypatch.setattr(tk, "cap_refusal", _none)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    monkeypatch.setattr(tt, "case_asset_facts", _facts)
    monkeypatch.setattr(oc, "current_version", _version)
    monkeypatch.setattr(tb, "load", _load)
    return made


async def _share(world: World, *, digest: bool = True, target: str = "") -> None:
    """One ticket opened for A, then followed by B and C, rendered for the three."""
    a, b, c = world.cases
    tracker = world.infra if target else world.its
    await tk.ensure_ticket(
        world.db,
        a,
        cast(Any, tracker),
        SYNC,
        integration=f"int-{target or 'default'}",
        base_url=BASE,
        now=NOW,
        steps=[STEPS["A"]],
        target=target,
    )
    first = a.tickets[0]
    for case in (b, c):
        case.tickets = [{**first, "sync": {k: v for k, v in first["sync"].items() if k != "plan_steps"}}]
    assert await tk.render_shared(world.db, a, a.tickets[0], tracker, SYNC, base_url=BASE, now=NOW)
    (issue,) = tracker.issues.values()
    # The labels a release before #6871 wrote, one per case and per behaviour: they go with their case.
    former = {ref for case in world.cases for ref in tk.own_references(case, case.tickets[0])}
    issue.labels += ["set-by-a-person", *sorted(former)]
    assert "(and 2 more CTEM cases)" in issue.title and all(step in issue.body for step in STEPS.values())
    if not digest:
        for case in world.cases:
            ticket = case.tickets[0]
            case.tickets = [{**ticket, "sync": {k: v for k, v in ticket["sync"].items() if k != "body_digest"}}]


def _assert_off(issue: Issue, left: CtemCase, *remaining: CtemCase) -> None:
    """Nothing of *left* is on the ticket but the comment that says it left."""
    assert str(left.id) not in issue.body and left.title not in issue.body and left.title not in issue.title
    assert not any(label.startswith(tk.correlation_of(left)) for label in issue.labels)
    assert tk.correlation_of(left) not in issue.body
    assert {"xtm-ctem", "set-by-a-person"} <= set(issue.labels)
    assert all(tk.managed_ticket(case) is not None for case in remaining)
    assert any(str(left.id) in text and "no longer follows this ticket" in text for text in issue.comments)


# --- A new ticket asked on a shared one ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("digest", [True, False])
async def test_a_new_ticket_asked_on_a_shared_one_takes_the_case_off_it(world: World, digest: bool) -> None:
    a, b, c = world.cases
    await _share(world, digest=digest)
    answer = await world.one(a, recreate=True, steps=[STEPS["A"]])
    assert answer["action"] == "created" and answer["created"]
    assert _record(a)["state"] == "in_sync" and answer["ticket"]["key"] == "ITS-2"
    assert any(b.title in note and c.title in note for note in answer["notes"])
    _assert_off(world.issue, a, b, c)
    await world.others_stay(b, c)
    # The next pass keeps the case on its own ticket.
    await world.pull(a)
    assert cast(dict[str, Any], tk.managed_ticket(a))["key"] == "ITS-2" and len(world.its.issues) == 2


@pytest.mark.asyncio
async def test_a_refused_new_ticket_changes_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    a = world.cases[0]
    await _share(world)

    async def _capped(*_a: Any, **_k: Any) -> dict[str, str]:
        return {"code": tk.REFUSED_DAILY_CAP, "reason": "the daily cap is reached"}

    monkeypatch.setattr(tk, "cap_refusal", _capped)
    before = (world.issue.title, world.issue.body, list(world.issue.labels), list(a.tickets))
    answer = await tk.sync_one(world.db, a, recreate=True, base_url=BASE, now=NOW)
    assert answer["refused"]["code"] == tk.REFUSED_DAILY_CAP
    assert (world.issue.title, world.issue.body, world.issue.labels, a.tickets) == before
    assert world.issue.comments == [] and len(world.its.issues) == 1


@pytest.mark.asyncio
async def test_a_new_ticket_that_fails_is_retried_and_never_returns_to_the_shared_one(world: World) -> None:
    a, b, c = world.cases
    await _share(world)
    world.its.refuse_create = world.its.refuse_marks = True
    answer = await world.one(a, recreate=True, steps=[STEPS["A"]])
    assert answer["action"] == "pending" and tk.managed_ticket(a) is None and tk.pending_creation(a) is not None
    assert any("may still be on the ticket" in note for note in answer["notes"])
    # The label of the case is still on the shared ticket: the retry opens a new one all the same.
    assert tk.correlation_of(a) in world.issue.labels
    world.its.refuse_create = False
    await world.pull(a, NOW + timedelta(hours=1))
    assert cast(dict[str, Any], tk.managed_ticket(a))["key"] == "ITS-2"
    await world.others_stay(b, c)


@pytest.mark.asyncio
async def test_a_new_ticket_asked_on_a_ticket_of_one_case_is_as_before(world: World) -> None:
    a = world.cases[0]
    await tk.ensure_ticket(world.db, a, cast(Any, world.its), SYNC, integration="int-default", base_url=BASE, now=NOW)
    answer = await world.one(a, recreate=True)
    # The live ticket is found by its label and kept, nothing said on it.
    assert answer["action"] == "relinked" and answer["ticket"]["key"] == SHARED and world.issue.comments == []


async def _share_with_team(world: World, *, pinned: bool = False) -> Issue:
    """The shared ticket opened by the team's behaviour, on its own tracker."""
    await _share(world, target="infra")
    if pinned:
        a = world.cases[0]
        a.tickets = [{**t, "sync": {**t["sync"], "pinned": True}} for t in a.tickets]
    return world.infra.issues["INFRA-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False])
async def test_a_new_ticket_is_opened_by_the_behavior_of_the_one_it_replaces(world: World, pinned: bool) -> None:
    a, b, c = world.cases
    issue = await _share_with_team(world, pinned=pinned)
    answer = await world.one(a, recreate=True, steps=[STEPS["A"]])
    assert answer["action"] == "created" and answer["ticket"]["key"] == "INFRA-2" and world.its.issues == {}
    assert answer["ticket"]["integration"] == "int-infra" and ticket_state.ticket_target(answer["ticket"]) == "infra"
    assert bool(_record(a).get("pinned")) is pinned
    new = world.infra.issues["INFRA-2"]
    assert new.labels == ["xtm-ctem"]
    assert ownership.references_in(new.body) == {tt.correlation_for(tk.correlation_of(a), "infra")}
    _assert_off(issue, a, b, c)
    assert issue.status == "open"
    assert [cast(dict[str, Any], tk.managed_ticket(case))["key"] for case in (b, c)] == ["INFRA-1", "INFRA-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("down", ["default", "infra"])
async def test_a_new_ticket_needs_the_tracker_of_the_one_it_replaces_alone(
    world: World, down: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = world.cases[0]
    issue = await _share_with_team(world)

    async def _adapter(_db: Any, *, target: Any = None, repository: str = "") -> Any:
        if target.id == down:
            return tk.NO_CREDENTIAL
        return world.infra if target.id == "infra" else world.its

    monkeypatch.setattr(tk, "adapter_for", _adapter)
    before = (issue.title, issue.body, list(issue.labels), list(a.tickets))
    answer = await world.one(a, recreate=True)
    assert world.its.issues == {}
    if down == "default":
        assert answer["action"] == "created" and answer["ticket"]["key"] == "INFRA-2"
    else:
        # Nothing is opened elsewhere, and the case keeps its ticket.
        assert answer["connected"] is False and answer["reason"] == tk.NO_CREDENTIAL
        assert (issue.title, issue.body, issue.labels, a.tickets) == before and issue.comments == []


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False])
async def test_a_new_ticket_that_fails_is_retried_with_the_same_team(world: World, pinned: bool) -> None:
    a = world.cases[0]
    await _share_with_team(world, pinned=pinned)
    world.infra.refuse_create = True
    assert (await world.one(a, recreate=True, steps=[STEPS["A"]]))["action"] == "pending"
    assert tk.pending_creation(a, "infra") is not None and tk.managed_ticket(a) is None
    # A second failure keeps the team too.
    await tk.sync_case_routed(world.db, a, BEHAVIORS, base_url=BASE, now=NOW + timedelta(hours=1))
    assert cast(dict[str, Any], tk.pending_creation(a, "infra"))["sync"]["attempts"] == 2
    world.infra.refuse_create = False
    # The assets route to the default behaviour: the new ticket is opened by the team of the one it replaces.
    await tk.sync_case_routed(world.db, a, BEHAVIORS, base_url=BASE, now=NOW + timedelta(days=1))
    ticket = cast(dict[str, Any], tk.managed_ticket(a))
    assert ticket["key"] == "INFRA-2" and bool(ticket["sync"].get("pinned")) is pinned and world.its.issues == {}
    assert tk.pending_creation(a) is None


@pytest.mark.asyncio
async def test_a_new_ticket_replaces_one_ticket_of_a_case_that_has_two(world: World) -> None:
    a = world.cases[0]
    await _share_with_team(world)
    await tk.ensure_ticket(
        world.db, a, cast(Any, world.its), SYNC, integration="int-default", base_url=BASE, now=NOW, target="default"
    )
    world.cases[1].tickets = [*world.cases[1].tickets, dict(a.tickets[-1])]
    answer = await world.one(a, recreate=True)
    assert answer["action"] == "created"
    assert {str(t["key"]) for t in tk.managed_tickets(a)} == {"INFRA-1", "ITS-2"}


# --- What the case leaves behind ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("digest", [True, False])
async def test_a_ticket_two_cases_left_is_the_last_one_s(world: World, digest: bool) -> None:
    a, b, c = world.cases
    await _share(world, digest=digest)
    await world.one(a, detach=True, actor="person")
    _assert_off(world.issue, a, b, c)
    # The ticket was opened for A: its reference is now B's, on the ticket and on both records.
    assert world.issue.body.rstrip().endswith(tk.reference_line(tk.correlation_of(b)))
    assert _record(b)["correlation"] == _record(c)["correlation"] == tk.correlation_of(b)
    assert await tk.ticket_origin(b, b.tickets[0], world.its, others=[c]) == ownership.CREATED
    assert ownership.proves_created(await world.its.read_body(SHARED))

    if not digest:
        for case in (b, c):
            case.tickets = [{**t, "sync": {**t["sync"], "body_digest": ""}} for t in case.tickets]
    await world.one(b, detach=True, actor="person")
    _assert_off(world.issue, b, c)
    assert world.issue.title == c.title and tk.SHARED_SECTION_PREFIX not in world.issue.body
    assert STEPS["C"] in world.issue.body and STEPS["A"] not in world.issue.body
    assert _record(c)["correlation"] == tk.correlation_of(c)
    await world.others_stay(c)

    # The last case leaves: the ticket keeps its history.
    before = (world.issue.title, world.issue.body, list(world.issue.labels), list(world.issue.comments))
    await world.one(c, detach=True, actor="person")
    assert (world.issue.title, world.issue.body, world.issue.labels, world.issue.comments) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["outside", "inside"])
async def test_a_person_s_line_keeps_the_description(world: World, where: str) -> None:
    a, b, c = world.cases
    await _share(world, digest=False)
    note = "Ask the night shift before the restart"
    lines = world.issue.body.split("\n")
    at = 1 if where == "outside" else next(i for i, line in enumerate(lines) if STEPS["A"] in line) + 1
    lines[at:at] = ["", note, ""]
    world.issue.body = "\n".join(lines)
    before = world.issue.body
    await world.one(a, detach=True, actor="person")
    assert world.issue.body == before
    assert any(ownership.KEPT_DROPS in text for text in world.issue.comments)
    # Its label goes all the same, and the others keep one reference.
    assert tk.correlation_of(a) not in world.issue.labels
    assert _record(b)["correlation"] == _record(c)["correlation"] == tk.correlation_of(b)
    await world.others_stay(b, c)


def test_only_the_heading_of_a_known_case_is_set_aside() -> None:
    known, other = str(uuid.uuid4()), str(uuid.uuid4())
    text = "\n".join(
        [
            f"## Case: [One]({BASE}/ctem/cases/{known})",
            f"CASE: [ONE]({BASE.upper()}/CTEM/CASES/{known.upper()})",
            f"## Case: [Two]({BASE}/ctem/cases/{other})",
            f"## Case: [One]({BASE}/ctem/cases/{known}) call the owner",
            "A note",
        ]
    )
    assert ownership.without_case_headings(text, [known]).split("\n") == text.split("\n")[2:]
    assert ownership.without_case_headings(text, []) == text


@pytest.mark.asyncio
async def test_a_ticket_never_written_for_all_its_cases_loses_the_text_of_the_one_that_left(world: World) -> None:
    a, b, _c = world.cases
    await tk.ensure_ticket(
        world.db, a, cast(Any, world.its), SYNC, integration="int-default", base_url=BASE, now=NOW, steps=[STEPS["A"]]
    )
    world.issue.labels.append("set-by-a-person")
    # B took the ticket over by its URL: its record alone says a person wrote it.
    assert (await world.one(b, adopt_url=SHARED))["action"] == "adopted"
    assert _record(b)["origin"] == ownership.LINKED
    await world.one(a, detach=True, actor="person")
    _assert_off(world.issue, a, b)
    assert world.issue.title == b.title and STEPS["B"] in world.issue.body


@pytest.mark.asyncio
async def test_a_case_that_left_an_unreachable_ticket_is_cleaned_at_the_next_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b, c = world.cases
    await _share(world, digest=False)

    async def _down(*_a: Any, **_k: Any) -> None:
        raise tk.TicketingError("the tracker does not answer")

    with monkeypatch.context() as patch:
        for name in ("comment", "release_marks", "read_body"):
            patch.setattr(world.its, name, _down)
        await world.one(a, detach=True, actor="person")
    assert tk.managed_ticket(a) is None and STEPS["A"] in world.issue.body
    await world.pull(b)
    assert STEPS["A"] not in world.issue.body and tk.correlation_of(a) not in world.issue.labels
    assert _record(b)["correlation"] == _record(c)["correlation"] == tk.correlation_of(b)


# --- Every other way to leave -------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("digest", [True, False])
@pytest.mark.parametrize("how", ["relink", "adopt", "closure"])
async def test_every_exit_leaves_the_ticket_clean(world: World, how: str, digest: bool) -> None:
    a, b, c = world.cases
    await _share(world, digest=digest)
    world.its.issues["ITS-9"] = Issue("Written by hand", "Do the work", ["theirs"])
    if how == "relink":
        assert (await world.one(a, relink_key="ITS-9", replace=True))["action"] == "relinked"
    elif how == "adopt":
        assert (await world.one(a, adopt_url="ITS-9"))["action"] == "adopted"
    else:
        a.state = "resolved"
        assert (await world.pull(a)).code == tk.DETACHED_SHARED
    _assert_off(world.issue, a, b, c)
    held = tk.managed_ticket(a)
    if how == "closure":
        assert held is None
    else:
        assert held is not None and held["key"] == "ITS-9"
        assert held["sync"]["correlation"] == tk.correlation_of(a)
    await world.others_stay(b, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["person", "routing"])
async def test_a_case_that_moves_leaves_a_shared_ticket_open(world: World, by: str) -> None:
    a, b, c = world.cases
    await _share(world)
    if by == "person":
        assert (await world.one(a, move_to="Infra"))["action"] == "moved"
    else:
        world.facts.append(tt.AssetFacts("alpha", owner_group="g-infra"))
        later = NOW + tk.MOVE_DAMPING + timedelta(hours=1)
        await tk.sync_case_routed(world.db, a, BEHAVIORS, create=True, by_person=True, base_url=BASE, now=later)
    assert [(t["key"], ticket_state.ticket_target(t)) for t in tk.managed_tickets(a)] == [("INFRA-1", "infra")]
    assert "https://t/INFRA-1" in world.issue.comments[0]
    _assert_off(world.issue, a, b, c)
    await world.others_stay(b, c)


@pytest.mark.asyncio
async def test_a_ticket_of_one_case_is_still_closed_by_its_move(world: World) -> None:
    a = world.cases[0]
    await tk.ensure_ticket(world.db, a, cast(Any, world.its), SYNC, integration="int-default", base_url=BASE, now=NOW)
    await world.one(a, move_to="Infra")
    assert world.issue.status == "cancelled" and "Moved by XTM One" in world.issue.comments[0]


@pytest.mark.asyncio
async def test_a_move_never_takes_the_shared_ticket_back_by_the_case_label(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two behaviours on one tracker: the shared ticket carries the label the other behaviour looks for."""
    a = world.cases[0]
    await _share(world, target="infra")

    async def _one_tracker(*_a: Any, **_k: Any) -> Tracker:
        return world.infra

    monkeypatch.setattr(tk, "adapter_for", _one_tracker)
    await world.one(a, move_to="Default")
    assert [(t["key"], ticket_state.ticket_target(t)) for t in tk.managed_tickets(a)] == [("INFRA-2", tb.DEFAULT_ID)]
    assert world.infra.issues["INFRA-1"].status == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("default_down", [False, True])
async def test_a_detach_writes_on_the_tracker_of_the_ticket_s_own_behaviour(
    world: World, default_down: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b, c = world.cases
    await _share(world, target="infra")
    issue = world.infra.issues["INFRA-1"]
    # Both forms of the label: the case's own and the one of its behaviour.
    assert {tk.correlation_of(a), tt.correlation_for(tk.correlation_of(a), "infra")} <= set(issue.labels)

    async def _adapter(_db: Any, *, target: Any = None, repository: str = "") -> Any:
        return world.infra if target.id == "infra" else (tk.NO_CREDENTIAL if default_down else world.its)

    monkeypatch.setattr(tk, "adapter_for", _adapter)
    answer = await world.one(a, detach=True, actor="person")
    assert answer["action"] == "detached" and world.its.issues == {}
    _assert_off(issue, a, b, c)
    reference = tt.correlation_for(tk.correlation_of(b), "infra")
    assert reference in issue.labels and issue.body.rstrip().endswith(tk.reference_line(reference))
    assert {t["sync"]["correlation"] for case in (b, c) for t in tk.managed_tickets(case)} == {reference}


# --- Jira by default, the ticket on GitHub ----------------------------------------------------


class GitHub(gh_tk.GitHubIssuesAdapter):
    """The real GitHub adapter over an in-memory issues API of one repository."""

    def __init__(self) -> None:
        super().__init__("token", "acme/app")
        self.issues: dict[str, Issue] = {}
        self.writes = 0

    def _answer(self, key: str) -> dict[str, Any]:
        issue = self.issues[key]
        return {
            "number": int(key.rpartition("#")[2]),
            "html_url": f"https://github.com/acme/app/issues/{key.rpartition('#')[2]}",
            "state": issue.status,
            "body": issue.body,
            "labels": [{"name": label} for label in issue.labels],
        }

    async def _call(self, method: str, path: str, action: str, **kwargs: Any) -> Any:
        if path == "graphql":
            return {}
        self.writes += method != "get"
        sent = kwargs.get("json") or {}
        _repos, owner, name, _issues, *rest = path.split("/")
        assert (owner, name) == ("acme", "app")
        if not rest:
            if method == "get":
                wanted = kwargs["params"]["labels"]
                return [self._answer(k) for k, i in self.issues.items() if wanted in i.labels]
            key = f"acme/app#{len(self.issues) + 1}"
            self.issues[key] = Issue(sent["title"], sent["body"], list(sent["labels"]))
            return self._answer(key)
        key = f"acme/app#{rest[0]}"
        issue = self.issues[key]
        if rest[1:] == ["comments"]:
            issue.comments.append(sent["body"])
        elif rest[1:] == ["labels"]:
            issue.labels += [label for label in sent["labels"] if label not in issue.labels]
        elif rest[1:2] == ["labels"]:
            issue.labels.remove(unquote(rest[2]))
        elif method == "patch":
            issue.title = sent.get("title", issue.title)
            issue.body = sent.get("body", issue.body)
            issue.status = sent.get("state", issue.status)
        return self._answer(key)


FIRST = "acme/app#1"


@pytest.fixture
def github(world: World) -> GitHub:
    tracker = GitHub()
    world.infra = cast(Any, tracker)
    world.facts.append(tt.AssetFacts(name="alpha", owner_group="g-infra", owner_label="Infra"))
    return tracker


async def _next_pass_opens_nothing(world: World, github: GitHub) -> None:
    held = len(github.issues)
    for case in world.cases:
        if tk.managed_ticket(case) is not None:
            await tk.sync_case_routed(world.db, case, BEHAVIORS, base_url=BASE, now=NOW + timedelta(days=2))
    assert len(github.issues) == held and world.its.issues == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("default_down", [False, True])
async def test_a_new_ticket_asked_on_a_shared_github_issue_is_a_github_issue(
    world: World, github: GitHub, default_down: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b, c = world.cases
    await _share(world, target="infra")
    asked: list[str] = []

    async def _adapter(_db: Any, *, target: Any = None, repository: str = "") -> Any:
        if target.id == "infra":
            asked.append(repository)
            return github
        return tk.NO_CREDENTIAL if default_down else world.its

    monkeypatch.setattr(tk, "adapter_for", _adapter)
    answer = await world.one(a, recreate=True, steps=[STEPS["A"]])
    assert answer["action"] == "created" and answer["ticket"]["key"] == "acme/app#2" and world.its.issues == {}
    assert set(asked) == {"acme/app"} and "alpha" in github.issues["acme/app#2"].body
    _assert_off(github.issues[FIRST], a, b, c)
    assert [t["key"] for case in (b, c) for t in tk.managed_tickets(case)] == [FIRST, FIRST]
    await _next_pass_opens_nothing(world, github)


@pytest.mark.asyncio
async def test_a_new_ticket_asked_on_a_live_github_issue_of_one_case_keeps_it(world: World, github: GitHub) -> None:
    a, b, c = world.cases
    await _share(world, target="infra")
    b.tickets, c.tickets = [], []
    answer = await world.one(a, recreate=True)
    assert answer["action"] == "relinked" and answer["ticket"]["key"] == FIRST
    assert set(github.issues) == {FIRST} and github.issues[FIRST].status == "open"
    await _next_pass_opens_nothing(world, github)


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["policy_refusal", "cap_refusal", "removed", "no_integration"])
async def test_a_new_github_issue_that_cannot_be_opened_changes_nothing(
    world: World, github: GitHub, why: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = world.cases[0]
    await _share(world, target="infra")
    held, writes = list(a.tickets), github.writes
    settings: list[Any] = []

    async def _refused(_db: Any, _case: Any, sync: Any, **_k: Any) -> dict[str, str]:
        settings.append(sync)
        return {"code": "refused", "reason": "the team's settings refuse it"}

    team = replace(BEHAVIORS.teams[0], sync=TicketingSync(labels=["infra-only"]))
    if why == "removed":
        behaviors = replace(BEHAVIORS, teams=())
    elif why == "no_integration":
        behaviors = replace(BEHAVIORS, teams=(replace(team, integration=""),))
    else:
        behaviors = replace(BEHAVIORS, teams=(team,))
        monkeypatch.setattr(tk, why, _refused)

    async def _load(*_a: Any, **_k: Any) -> tb.TicketBehaviors:
        return behaviors

    monkeypatch.setattr(tb, "load", _load)
    answer = await tk.sync_one(world.db, a, recreate=True, base_url=BASE, now=NOW)
    if why in {"removed", "no_integration"}:
        assert answer["connected"] is False and "no longer opens tickets" in answer["reason"]
    else:
        assert answer["refused"]["code"] == "refused" and settings == [team.sync]
    assert a.tickets == held and github.writes == writes and world.its.issues == {}


@pytest.mark.asyncio
async def test_a_detach_from_a_shared_github_issue_is_written_on_github(world: World, github: GitHub) -> None:
    a, b, c = world.cases
    await _share(world, target="infra")
    assert (await world.one(a, detach=True, actor="person"))["action"] == "detached"
    _assert_off(github.issues[FIRST], a, b, c)
    await _next_pass_opens_nothing(world, github)


# --- What the caller is told ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["relink_key", "adopt_url"])
async def test_a_link_to_a_followed_ticket_names_its_cases(world: World, how: str) -> None:
    a, b, _c = world.cases
    await tk.ensure_ticket(world.db, a, cast(Any, world.its), SYNC, integration="int-default", base_url=BASE, now=NOW)
    answer = await world.one(b, **{how: SHARED})
    assert any("is shared: 1 other open case(s) follow it" in n and a.title in n for n in answer["notes"])


# --- The marks, per tracker -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_jira_removes_the_named_labels_alone_in_one_write(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = jira_tk.JiraAdapter("https://jira.example", {}, "ITS")
    writes: list[Any] = []

    async def _call(method: str, _path: str, _action: str, **kw: Any) -> Any:
        if method == "get":
            return {"fields": {"labels": ["xtm-ctem", "xtm-ctem-a", "xtm-ctem-b", "theirs"]}}
        writes.append(kw["json"])
        return {}

    monkeypatch.setattr(adapter, "_call", _call)
    await adapter.release_marks("ITS-1", ["xtm-ctem-a", "xtm-ctem-a--infra"], "xtm-ctem-c")
    assert writes == [{"update": {"labels": [{"remove": "xtm-ctem-a"}]}}]
    await adapter.release_marks("ITS-1", ["xtm-ctem-gone"], "")
    assert len(writes) == 1


@pytest.mark.asyncio
async def test_github_removes_the_named_labels_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = gh_tk.GitHubIssuesAdapter("token", "acme/app")
    calls: list[tuple[str, str]] = []

    async def _call(method: str, path: str, _action: str, **_kw: Any) -> Any:
        calls.append((method, path))
        return {"labels": [{"name": "xtm-ctem"}, {"name": "xtm-ctem-a"}, {"name": "theirs"}]}

    monkeypatch.setattr(adapter, "_call", _call)
    await adapter.release_marks("acme/app#4", ["xtm-ctem-a", "xtm-ctem-a--infra"], "xtm-ctem-b")
    assert calls[1:] == [("delete", "repos/acme/app/issues/4/labels/xtm-ctem-a")]


@pytest.mark.asyncio
@pytest.mark.parametrize("held, moved", [("xtm-ctem-a", True), ("xtm-ctem-b", False), ("their-own", False)])
async def test_servicenow_moves_its_one_reference(held: str, moved: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = sn_tk.ServiceNowAdapter("https://sn.example", {}, "incident")
    writes: list[Any] = []

    async def _call(method: str, _url: str, _action: str, **kw: Any) -> Any:
        if method == "get":
            return [{"sys_id": "1", "correlation_id": held}]
        writes.append(kw["json"])
        return {}

    monkeypatch.setattr(adapter, "_call", _call)
    await adapter.release_marks("INC1", ["xtm-ctem-a"], "xtm-ctem-c")
    assert writes == ([{"correlation_id": "xtm-ctem-c"}] if moved else [])
