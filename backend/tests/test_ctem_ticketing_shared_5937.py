"""#5937: one ticket followed by several open CTEM cases.

- One shared rendering whatever the sync order: the shared title, one section per case linking its
  own case, the labels of every case; no case rewrites it alone, and it is written again only when
  the set of cases changes.
- A terminal state (accepted risk, resolved) on one case takes that case off the ticket: no status
  pushed, the other cases stay linked and in sync, the ticket says which case left.
- A person's detach takes one case off; the others stay linked and the comment names the case.
- A closure without the work done names every case it reaches; a push error never offers a status
  mapping fix on a shared ticket; the reopen comment names no transition and lists the other cases.
- A pre-fix shared ticket (each record stamped ``body_format``) is rebuilt at its next sync.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.cases import remediation_preconditions
from app.services.ctem.decisions import gate_order as ctem_gate_order
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from app.services.organization.profile import TicketingSync

NOW = datetime(2026, 12, 16, 16, 0, tzinfo=UTC)
BASE = "https://xtm.example"
SYNC = TicketingSync()
ORG = uuid.uuid4()


@pytest.fixture(autouse=True)
def _no_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(db: object, case: object) -> bool:
        return False

    async def _scope(db: object, case: object, *a: object, **k: object) -> None:
        return None

    async def _none(db: object, case_id: object) -> list[str]:
        return []

    from app.services.ctem.assets import case_versions as ctem_case_versions

    monkeypatch.setattr(ctem_gate_order, "waits_on_gate", _never)
    monkeypatch.setattr(ctem_case_versions, "ticket_scope", _scope)
    monkeypatch.setattr(remediation_preconditions, "remediation_preconditions", _none)
    monkeypatch.setattr(tk, "approved_steps", _none)
    monkeypatch.setattr(tk, "unapproved_steps", _none)


class Adapter:
    provider = "jira"

    def __init__(self) -> None:
        self.status = "open"
        self.title = ""
        self.body = ""
        self.labels: list[str] = []
        self.comments: list[str] = []
        self.transitions: list[str] = []
        self.rewrites = 0
        self.fail_transition: str = ""

    def _remote(self) -> tk.RemoteTicket:
        return tk.RemoteTicket(key="ITS-1", url="https://jira/browse/ITS-1", status=self.status, external_status="")

    async def read_status(self, key: str) -> tk.RemoteTicket:
        return self._remote()

    async def update(self, key: str, draft: tk.TicketDraft, *, status: str | None = None) -> tk.RemoteTicket:
        self.title = draft.title
        if status and status != self.status:
            if self.fail_transition:
                raise tk.TicketingError(self.fail_transition, fix="map a Jira status", fix_code="map_jira_status")
            self.transitions.append(status)
            self.status = status
        return self._remote()

    async def rewrite_body(self, key: str, draft: tk.TicketDraft) -> None:
        self.rewrites += 1
        self.body = draft.description

    async def read_body(self, key: str) -> ownership.RemoteBody:
        return ownership.RemoteBody(self.body, stamped=True)

    async def add_labels(self, key: str, labels: list[str]) -> None:
        self.labels = list(dict.fromkeys([*self.labels, *labels]))

    async def comment(self, key: str, text: str) -> None:
        self.comments.append(text)


class Session:
    """Answers the shared-ticket read as PostgreSQL would: the open cases of the organization naming the key."""

    def __init__(self, cases: list[CtemCase]) -> None:
        self.cases = cases
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        """#6871: the creation is committed before the tracker is called."""

    async def get(self, *_args: Any, **_options: Any) -> None:
        """#6871: the case is read again once the tracker answered."""

    async def execute(self, statement: Any) -> Any:
        rows = [c for c in self.cases if c.state in OPEN_STATES and "ITS-1" in str(c.tickets)]
        return type("R", (), {"scalars": lambda self: type("S", (), {"all": lambda s: list(rows)})()})()


def _case(title: str, minutes: int, severity: str = "P2") -> CtemCase:
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=title,
        remediation_kind="patch",
        keys=[],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        trigger_path="new_exposure",
        risk_scenario_ids=[],
        severity=severity,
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


def _link(case: CtemCase, correlation: str, *, body_format: str | None = None) -> None:
    sync: dict[str, Any] = {
        "state": "in_sync",
        "since": NOW.isoformat(),
        "provider": "jira",
        "correlation": correlation,
    }
    if body_format:
        sync["body_format"] = body_format
    case.tickets = [
        {
            "integration": "jira",
            "key": "ITS-1",
            "url": "https://jira/browse/ITS-1",
            "status": "open",
            "at": NOW.isoformat(),
            "sync": sync,
        }
    ]


def _three(*, pre_fix: bool = False) -> tuple[list[CtemCase], Session, Adapter]:
    a = _case("Patch .NET Framework on the web farm", 0, "P2")
    b = _case("Close the exposure of admin.example.com", 1, "P1")
    c = _case("CVE-2026-1234 on the mail gateway", 2, "P3")
    correlation = tk.correlation_of(b)
    for case in (a, b, c):
        _link(case, correlation, body_format=tk.BODY_FORMAT if pre_fix else None)
    adapter = Adapter()
    # The ticket the sync opened for B alone, with the label it opened it with.
    adapter.body = tk.draft_of(b, SYNC, base_url=BASE, now=NOW, provider="jira").description
    return [a, b, c], Session([a, b, c]), adapter


def _assert_shared(cases: list[CtemCase], adapter: Adapter) -> None:
    a, b, c = cases
    assert adapter.title.startswith("Patch .NET Framework on the web farm") and "and 2 more CTEM cases" in adapter.title
    for case in cases:
        assert f"{BASE}/ctem/cases/{case.id}" in adapter.body
        # #6871: no label names a case; the description does, and each case finds the ticket from it.
        assert tk.correlation_of(case) in ownership.references_in(adapter.body)
        assert f"{tk.SHARED_SECTION_PREFIX}[{case.title}]" in adapter.body
    assert adapter.labels == ["xtm-ctem"]
    # Sections in creation order, the ticket's own correlation as the footer.
    assert adapter.body.index(str(a.id)) < adapter.body.index(str(b.id)) < adapter.body.index(str(c.id))
    assert adapter.body.rstrip().endswith(tk.reference_line(tk.correlation_of(b)))


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 2, 0)])
async def test_a_ticket_shared_by_three_cases_has_one_rendering_in_any_sync_order(order: tuple[int, int, int]) -> None:
    cases, db, adapter = _three()
    for index in order:
        await tk.sync_case(db, cases[index], adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
    _assert_shared(cases, adapter)
    # Written once for the set of cases, every record stamped together; a second pass writes nothing.
    assert adapter.rewrites == 1
    for case in cases:
        record = tk.managed_ticket(case)["sync"]  # type: ignore[index]
        assert record["body_format"] == tk.BODY_FORMAT and record["shared_signature"] == tk.shared_signature(cases)
        assert record["state"] == "in_sync"
    for case in cases:
        await tk.sync_case(db, case, adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
    assert adapter.rewrites == 1


@pytest.mark.asyncio
async def test_a_pre_fix_shared_ticket_is_rebuilt_once_at_its_next_sync() -> None:
    cases, db, adapter = _three(pre_fix=True)
    adapter.body = tk.draft_of(cases[2], SYNC, base_url=BASE, now=NOW, provider="jira").description
    await tk.sync_case(db, cases[2], adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
    _assert_shared(cases, adapter)
    assert adapter.rewrites == 1


@pytest.mark.asyncio
async def test_detaching_one_case_leaves_the_others_linked_in_sync_and_the_comment_names_it() -> None:
    cases, db, adapter = _three()
    a, b, c = cases
    await tk.sync_case(db, b, adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
    outcome = tk.detach_managed_ticket(db, a, now=NOW, actor="person")  # type: ignore[arg-type]
    notes = await tk.leave_shared_ticket(
        cast(AsyncSession, db),
        a,
        a.tickets[0],
        adapter,
        SYNC,
        [b, c],
        reason="detached by person",
        base_url=BASE,
        now=NOW,
    )
    assert outcome.action == "detached" and tk.managed_ticket(a) is None
    assert tk.managed_ticket(b) is not None and tk.managed_ticket(c) is not None
    assert adapter.comments and str(a.id) in adapter.comments[-1] and str(b.id) in adapter.comments[-1]
    assert "stays linked to 2 other case(s)" in notes[0]
    # Re-rendered for the two cases left, A's section gone.
    assert str(a.id) not in adapter.body and str(b.id) in adapter.body and "and 1 more CTEM case)" in adapter.title
    for case in (b, c):
        await tk.sync_case(db, case, adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
        assert tk.managed_ticket(case)["sync"]["state"] == "in_sync"  # type: ignore[index]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["accepted_risk", "resolved"])
async def test_a_terminal_state_on_one_case_never_moves_the_shared_ticket(state: str) -> None:
    cases, db, adapter = _three()
    a, b, c = cases
    adapter.status = "in_progress"
    a.state = state
    outcome = await tk.sync_case(db, a, adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
    assert adapter.transitions == [] and adapter.status == "in_progress"
    assert outcome.code == tk.DETACHED_SHARED and not outcome.error
    assert tk.managed_ticket(a) is None and any("detached" in str(getattr(r, "to_value", "")) for r in db.added)
    assert tk.managed_ticket(b) is not None and tk.managed_ticket(c) is not None
    assert all(tk.managed_ticket(x)["sync"]["state"] == "in_sync" for x in (b, c))  # type: ignore[index]
    assert all((tk.managed_ticket(x)["sync"].get("fix_code") != "map_jira_status") for x in (b, c))  # type: ignore[index]
    assert str(a.id) in adapter.comments[-1]


@pytest.mark.asyncio
async def test_a_closure_without_the_work_done_names_every_case_it_reaches() -> None:
    cases, db, adapter = _three()
    a, b, c = cases
    adapter.status = "cancelled"
    outcome = await tk.pull_ticket_status(db, a, adapter, SYNC, now=NOW)  # type: ignore[arg-type]
    assert outcome.code == tk.DETACHED_BY_OWNER
    shared = next(n for n in outcome.notes if "shared" in n)
    assert "2 other case(s)" in shared and b.title in shared and c.title in shared


@pytest.mark.asyncio
async def test_a_failed_reopen_of_a_shared_ticket_offers_no_status_mapping_and_names_the_cases() -> None:
    cases, db, adapter = _three()
    a, b, _c = cases
    for case in cases:
        tk.managed_ticket(case)["status"] = "done"  # type: ignore[index]
        tk.managed_ticket(case)["sync"]["closed_by_case"] = True  # type: ignore[index]
    adapter.status = "done"
    adapter.fail_transition = "no Jira transition of ITS-1 leads to open"
    outcome = await tk.push_case_state(db, a, adapter, SYNC, base_url=BASE, now=NOW)  # type: ignore[arg-type]
    assert outcome.error
    record = tk.managed_ticket(a)["sync"]  # type: ignore[index]
    assert record["fix_code"] != "map_jira_status" and "shared with 2 other" in record["fix"]
    adapter.fail_transition = ""
    await tk.push_case_state(db, b, adapter, SYNC, base_url=BASE, now=NOW)  # type: ignore[arg-type]
    text = adapter.comments[-1]
    assert "Won't Do" not in text and str(a.id) in text and "reaches every one of these cases" in text


@pytest.mark.asyncio
async def test_a_shared_ticket_left_with_one_case_gets_its_full_own_body_back(monkeypatch: pytest.MonkeyPatch) -> None:
    cases, db, adapter = _three()
    a, b, c = cases
    await tk.sync_case(db, a, adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
    assert tk.managed_ticket(a)["sync"]["shared_signature"]  # type: ignore[index]

    async def _preconditions(db: object, case_id: object) -> list[str]:
        return ["Confirm the maintenance window with the web farm owner"]

    async def _steps(db: object, case_id: object) -> list[str]:
        return ["Apply KB5034439 on every web farm node"]

    monkeypatch.setattr(remediation_preconditions, "remediation_preconditions", _preconditions)
    monkeypatch.setattr(tk, "approved_steps", _steps)
    # B and C left the ticket: A alone follows it, and its own body comes back whole and stamped.
    written = await tk.render_shared(
        cast(AsyncSession, db),
        a,
        tk.managed_ticket(a),  # type: ignore[arg-type]
        adapter,
        SYNC,
        base_url=BASE,
        now=NOW,
        others=[],
    )
    assert written
    assert "Confirm the maintenance window with the web farm owner" in adapter.body
    assert "Apply KB5034439 on every web farm node" in adapter.body
    assert (
        tk.SHARED_SECTION_PREFIX not in adapter.body and str(b.id) not in adapter.body and str(c.id) not in adapter.body
    )
    assert adapter.body.rstrip().endswith(tk.reference_line(tk.correlation_of(b)))
    record = tk.managed_ticket(a)["sync"]  # type: ignore[index]
    assert not record.get("shared_signature") and record["body_format"] == tk.BODY_FORMAT


def test_the_reopen_comment_names_no_transition() -> None:
    case = _case("A case", 0)
    text = tk.reopen_comment(case, base_url=BASE)
    assert "Won't Do" not in text and "Cancelled" not in text and "close this ticket without doing the work" in text


def test_a_ticket_followed_by_one_case_keeps_its_own_body_and_title() -> None:
    case = _case("Patch .NET Framework on the web farm", 0)
    draft = tk.shared_draft([case], SYNC, correlation=tk.correlation_of(case), base_url=BASE, now=NOW, provider="jira")
    assert draft.title == "Patch .NET Framework on the web farm"
    assert draft.labels == ("xtm-ctem",) and draft.correlation == tk.correlation_of(case)
