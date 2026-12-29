# SPDX-License-Identifier: Apache-2.0

"""An indicative SLA never files a card; a hand-recorded ticket joins the routed sync (#5620).

* The seeded "Loop reminder due" prompt no longer stops at the SLA nor files a ``ctem:`` card when it
  passes (any key, any title); the card comes only on a new fact or once per stale-ticket window.
* ``ticket_follow_up`` (served on ``get_ctem_case``) states when the case's tickets are next asked
  about: the behaviour's ``stale_decision_days`` (default 7) from the ticket's last change, never the
  SLA; "keep waiting" on a stale ticket re-arms at now plus the window.
* ``sync_case_routed`` adopts a ticket recorded by hand of a configured behaviour (a GitHub issue of
  the behaviour's repository included) instead of answering "no ticket for this case".

No database: sessions and adapters are fakes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import app.agents.builtin_agents as ba
from app.models.ctem_case import CtemCase
from app.services.ctem.cases import ticket_record
from app.services.ctem.decisions import gate_order as ctem_gate_order
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.organization.profile import TicketingSync

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
GITHUB = "22222222-2222-2222-2222-222222222222"


def _reminder_prompt() -> str:
    (reminder,) = [a for a in ba.CTEM_F1_ASSIGNMENTS if a["name"] == ba.CTEM_LOOP_REMINDER]
    return str(reminder["prompt"])


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Patch openssl",
        remediation_kind="close_exposure",
        keys=["k"],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        trigger_path="new_exposure",
        risk_scenario_ids=[],
        severity="P1",
        # The SLA is long past: it must change nothing below.
        sla_due_at=NOW - timedelta(days=20),
        sla_breached_at=NOW - timedelta(days=20),
        tickets=[],
        validations=[],
        validation_plan=True,
        resolution_kind=None,
        fixed_version=None,
    )
    base.update(kw)
    return CtemCase(**base)


def _ticket(at: datetime, *, status: str = "open", target: str = "") -> dict[str, Any]:
    sync: dict[str, Any] = {"state": "in_sync", "since": at.isoformat(), "provider": "jira", "correlation": "c"}
    if target:
        sync["target"] = target
    return {"integration": "jira-1", "key": "SEC-1", "url": "u", "status": status, "at": at.isoformat(), "sync": sync}


def _behaviors(days: int | None = None) -> tb.TicketBehaviors:
    sync = TicketingSync(stale_decision_days=days) if days else TicketingSync()
    default = tb.Behavior(
        id=tb.DEFAULT_ID, row_id=uuid.uuid4(), name="Default", is_default=True, integration="jira-1", sync=sync
    )
    return tb.TicketBehaviors(default_behavior=default)


# -- 1. The seeded prompt --------------------------------------------------------


def test_the_sla_is_never_the_trigger_of_a_card_whatever_its_key() -> None:
    prompt = _reminder_prompt()
    assert "only if the case's SLA has not passed" not in prompt
    assert "past it, file a needs_human" not in prompt
    assert "never by itself a reason for a needs_human item, whatever its key" in prompt
    for key in ("`ctem:progress:`", "`ctem:f1:progress:`", "`ctem:f1:ticket-status:`", "`ctem:f1:ticket-overdue:`"):
        assert key in prompt
    assert "or title" in prompt


def test_inside_the_window_a_card_only_on_a_new_fact() -> None:
    prompt = _reminder_prompt()
    assert "`ticket_follow_up`" in prompt and "`next_check_at`" in prompt
    assert "at most one compact progress note" in prompt
    for fact in ("closed, reopened, cancelled or detached", "the exposure grows", "KEV", "re-test failed"):
        assert fact in prompt
    # A wider inventory match or a scope change is not a growth (fourth sighting of #5620).
    assert "inventory match rule or the case's scope changed is never" in prompt


def test_the_stale_card_says_what_is_stale_and_keep_waiting_rearms_at_the_window() -> None:
    prompt = _reminder_prompt()
    assert "at most one stale-ticket decision per window" in prompt
    assert "unchanged since when, the exposure count and the read it comes from" in prompt
    assert "never the next day" in prompt
    assert "never asked again unless the facts changed" in prompt


def test_an_answer_on_a_ticket_case_rearms_at_the_window_or_the_free_text_days() -> None:
    # The answered-gate resumer and the case listener are seeded from this module: read its source.
    source = Path(ba.__file__).read_text(encoding="utf-8")
    assert "arms `ticket_follow_up.window_days` from now" in source
    assert "'recheck in N days' arms N days" in source
    # The sla_breached rule stays as it was.
    assert "the SLA is indicative, never a decision trigger" in source


# -- 2. The window ------------------------------------------------------------------


def test_the_window_setting_defaults_to_seven_days_and_is_bounded() -> None:
    assert TicketingSync().stale_decision_days == 7
    for bad in (0, 91):
        with pytest.raises(ValidationError):
            TicketingSync(stale_decision_days=bad)


def test_an_unchanged_ticket_is_not_stale_before_the_window_whatever_the_sla() -> None:
    case = _case(tickets=[_ticket(NOW - timedelta(days=3))])
    out = tk.ticket_follow_up(case, _behaviors(), NOW)
    assert out is not None and out["stale"] is False and out["window_days"] == 7
    assert out["next_check_at"] == (NOW + timedelta(days=4)).isoformat()


def test_day_seven_is_stale_and_keep_waiting_rearms_seven_days_later() -> None:
    case = _case(tickets=[_ticket(NOW - timedelta(days=7))])
    out = tk.ticket_follow_up(case, _behaviors(), NOW)
    assert out is not None and out["stale"] is True
    assert out["next_check_at"] == (NOW + timedelta(days=7)).isoformat()
    assert out["tickets"][0]["unchanged_since"] == (NOW - timedelta(days=7)).isoformat()


def test_a_ticket_that_moves_restarts_the_window() -> None:
    case = _case(tickets=[_ticket(NOW - timedelta(days=6))])
    # The pull writes the move through record_ticket, which stamps ``at`` with the move's time.
    ticket_record.record_ticket(
        _Session(),  # type: ignore[arg-type]
        case,
        integration="jira-1",
        key="SEC-1",
        status="in_progress",
        now=NOW - timedelta(days=4),
        sync=dict(case.tickets[0]["sync"]),
    )
    assert case.tickets[0]["at"] == (NOW - timedelta(days=4)).isoformat()
    out = tk.ticket_follow_up(case, _behaviors(), NOW)
    assert out is not None and out["stale"] is False
    assert out["next_check_at"] == (NOW + timedelta(days=3)).isoformat()


def test_the_behaviour_window_applies_and_a_done_ticket_has_no_follow_up() -> None:
    case = _case(tickets=[_ticket(NOW - timedelta(days=3))])
    out = tk.ticket_follow_up(case, _behaviors(days=3), NOW)
    assert out is not None and out["stale"] is True and out["window_days"] == 3
    done = _case(tickets=[_ticket(NOW - timedelta(days=30), status="done")])
    assert tk.ticket_follow_up(done, _behaviors(), NOW) is None
    assert tk.ticket_follow_up(_case(), _behaviors(), NOW) is None


# -- 3. The routed sync adopts a hand-recorded ticket -----------------------------


class _GitHubAdapter:
    provider = "github"

    def __init__(self) -> None:
        self.reads: list[str] = []

    async def read_status(self, key: str) -> tk.RemoteTicket:
        self.reads.append(key)
        return tk.RemoteTicket(key=key, url=f"https://github.com/{key.replace('#', '/issues/')}", status="in_progress")


class _Session:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> _GitHubAdapter:
    adapter = _GitHubAdapter()

    async def _adapter_for(db: Any, *, target: Any = None, repository: str = "") -> Any:
        return adapter

    async def _facts(db: Any, case: Any) -> list[tt.AssetFacts]:
        return [tt.AssetFacts("host-1")]

    async def _no_gate(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    monkeypatch.setattr(tt, "case_asset_facts", _facts)
    monkeypatch.setattr(ctem_gate_order, "waits_on_gate", _no_gate)
    return adapter


def _github_behaviors() -> tb.TicketBehaviors:
    default = tb.Behavior(
        id=tb.DEFAULT_ID,
        row_id=uuid.uuid4(),
        name="Default",
        is_default=True,
        integration=GITHUB,
        repository="acme/ops",
    )
    return tb.TicketBehaviors(default_behavior=default)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [GITHUB, "github", "GitHub"])
async def test_a_hand_recorded_github_issue_is_adopted_at_the_next_scheduled_sync(
    github: _GitHubAdapter, stored: str
) -> None:
    case = _case(
        tickets=[{"integration": stored, "key": "acme/ops#42", "url": None, "status": "open", "at": NOW.isoformat()}]
    )
    out = await tk.sync_case_routed(_Session(), case, _github_behaviors(), now=NOW)  # type: ignore[arg-type]
    assert not any("no ticket" in note for note in out.notes)
    assert any("recorded by hand joined the sync" in note for note in out.notes)
    managed = tk.managed_tickets(case)
    assert len(managed) == 1 and managed[0]["key"] == "acme/ops#42" and managed[0]["integration"] == GITHUB
    # Its status is read in the same pass, and the routing keeps it where the person put it.
    assert github.reads == ["acme/ops#42"] and managed[0]["status"] == "in_progress"
    assert managed[0]["sync"].get("pinned") is True
    # A second pass adopts nothing twice.
    await tk.sync_case_routed(_Session(), case, _github_behaviors(), now=NOW + timedelta(days=1))  # type: ignore[arg-type]
    assert len(case.tickets) == 1


@pytest.mark.asyncio
async def test_a_case_with_no_ticket_at_all_still_answers_no_ticket(github: _GitHubAdapter) -> None:
    out = await tk.sync_case_routed(_Session(), _case(), _github_behaviors(), now=NOW)  # type: ignore[arg-type]
    assert out.notes and "no ticket yet" in out.notes[0] and github.reads == []


@pytest.mark.asyncio
async def test_a_ticket_of_another_integration_stays_a_reference(github: _GitHubAdapter) -> None:
    case = _case(
        tickets=[{"integration": "servicenow", "key": "INC1", "url": None, "status": "open", "at": NOW.isoformat()}]
    )
    await tk.sync_case_routed(_Session(), case, _github_behaviors(), now=NOW)  # type: ignore[arg-type]
    assert tk.managed_tickets(case) == [] and github.reads == []
    assert case.tickets[0].get("sync") is None
