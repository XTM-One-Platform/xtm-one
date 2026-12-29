# SPDX-License-Identifier: Apache-2.0
"""#6005: a ticket lists only the steps of the Mobilize option a person chose.

- Payload steps keyed by option (``remediation_steps_by_option``): the shared flat list plus the
  answered option's own list, never another option's steps.
- A flat payload list ties no step to an option: the caller's ``steps`` win over it, and the
  source of the steps written is named (``option_steps``, ``payload``, ``argument``).
- A sync of an open ticket with ``steps`` rewrites its steps section, or says why nothing was written.
- A body rewrite reproduces the steps the ticket was written with, never the decision's flat list.
- The seeded orchestrators write per-option steps; the coordinator follows the new precedence.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import remediation_preconditions
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_ticketing import NOW, SYNC, FakeAdapter, FakeSession, _case

SHARED = ["Take a backup of the device policy"]
A_ONLY = ["Patch the agent to 7.2 on every laptop"]
B_ONLY = ["Option B only: change the device policy to block USB storage"]
ASK = {"options": [{"key": "A", "label": "Patch"}, {"key": "B", "label": "Change the policy"}]}


class _RewriteAdapter(FakeAdapter):
    """A fake adapter that can rewrite a description and keeps every draft it was given."""

    def __init__(self, fail: str | None = None) -> None:
        super().__init__()
        self.drafts: list[tuple[str, tk.TicketDraft]] = []
        self.rewrite_fail = fail
        self.body = ""

    async def create(self, draft: tk.TicketDraft) -> tk.RemoteTicket:
        self.drafts.append(("create", draft))
        self.body = draft.description
        created: tk.RemoteTicket = await super().create(draft)
        return created

    async def rewrite_body(self, key: str, draft: tk.TicketDraft) -> None:
        if self.rewrite_fail:
            raise tk.TicketingError(self.rewrite_fail)
        self.drafts.append(("rewrite", draft))
        self.body = draft.description

    async def read_body(self, key: str) -> ownership.RemoteBody:
        return ownership.RemoteBody(self.body, stamped=True)


def _db() -> AsyncSession:
    return cast(AsyncSession, FakeSession())


def _ad(adapter: FakeAdapter) -> Any:
    """A fake adapter typed for the layer's calls (its ``provider`` is an instance attribute)."""
    return adapter


@pytest.fixture(autouse=True)
def _no_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import case_versions as ctem_case_versions

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _empty(*_a: Any, **_k: Any) -> list[str]:
        return []

    async def _flat(*_a: Any, **_k: Any) -> list[str]:
        return [*SHARED, *B_ONLY]

    monkeypatch.setattr(ctem_case_versions, "ticket_scope", _none)
    monkeypatch.setattr(remediation_preconditions, "remediation_preconditions", _empty)
    # The decision's flat list holds an option-only step: no rewrite may bring it back.
    monkeypatch.setattr(tk, "approved_steps", _flat)
    monkeypatch.setattr(tk, "unapproved_steps", _empty)


def _steps_in(description: str) -> list[str]:
    lines = description.splitlines()
    if tk.STEPS_HEADING not in lines:
        return []
    out: list[str] = []
    for line in lines[lines.index(tk.STEPS_HEADING) + 1 :]:
        head, _, rest = line.partition(". ")
        if not (head.isdigit() and rest):
            break
        out.append(rest)
    return out


def test_steps_keyed_by_option_list_only_the_answered_option() -> None:
    payload = {
        tk.STEPS_PAYLOAD_KEY: SHARED,
        tk.STEPS_BY_OPTION_PAYLOAD_KEY: {"A": A_ONLY, "B": B_ONLY},
    }
    assert tk.plan_of_decision(payload, ASK, "a") == ([*SHARED, *A_ONLY], tk.STEPS_FROM_OPTION)
    assert tk.plan_of_decision(payload, ASK, "B") == ([*SHARED, *B_ONLY], tk.STEPS_FROM_OPTION)
    # An option with no list of its own gets the shared steps alone, as payload steps.
    assert tk.plan_of_decision({**payload, tk.STEPS_BY_OPTION_PAYLOAD_KEY: {"B": B_ONLY}}, ASK, "A") == (
        SHARED,
        tk.STEPS_FROM_PAYLOAD,
    )
    # A map wins over an option's own steps in the ask.
    ask = {"options": [{"key": "A", "steps": ["from the ask"]}, {"key": "B"}]}
    assert tk.plan_of_decision(payload, ask, "A")[0] == [*SHARED, *A_ONLY]


def test_the_option_steps_in_the_ask_still_win() -> None:
    ask = {"options": [{"key": "A", "steps": A_ONLY}, {"key": "B"}]}
    assert tk.plan_of_decision({tk.STEPS_PAYLOAD_KEY: B_ONLY}, ask, "A") == (A_ONLY, tk.STEPS_FROM_OPTION)
    assert tk.plan_of_decision({tk.STEPS_PAYLOAD_KEY: B_ONLY}, ask, "B") == (B_ONLY, tk.STEPS_FROM_PAYLOAD)
    assert tk.plan_of_decision(None, None, None) == ([], "")


def test_the_caller_steps_win_over_a_flat_payload_list() -> None:
    flat = [*SHARED, *A_ONLY, *B_ONLY]
    approved, source = tk.plan_of_decision({tk.STEPS_PAYLOAD_KEY: flat}, ASK, "A")
    assert source == tk.STEPS_FROM_PAYLOAD
    assert tk.pick_plan(approved, source, [*SHARED, *A_ONLY]) == ([*SHARED, *A_ONLY], tk.STEPS_FROM_ARGUMENT)
    assert tk.pick_plan(approved, source, []) == (flat, tk.STEPS_FROM_PAYLOAD)
    # The answered option's own steps win over the caller's.
    assert tk.pick_plan(A_ONLY, tk.STEPS_FROM_OPTION, ["other"]) == (A_ONLY, tk.STEPS_FROM_OPTION)
    assert tk.pick_plan([], "", []) == ([], "")


@pytest.mark.asyncio
async def test_a_created_ticket_lists_the_steps_given_and_records_them() -> None:
    adapter, case = _RewriteAdapter(), _case()
    plan = [*SHARED, *A_ONLY]
    await tk.ensure_ticket(_db(), case, _ad(adapter), SYNC, integration="jira", now=NOW, steps=plan)
    kind, created = adapter.drafts[-1]
    assert kind == "create" and _steps_in(created.description) == plan
    assert tk.recorded_plan(tk.managed_ticket(case)) == plan


@pytest.mark.asyncio
async def test_a_sync_with_steps_rewrites_the_steps_section() -> None:
    adapter, case = _RewriteAdapter(), _case()
    await tk.ensure_ticket(_db(), case, _ad(adapter), SYNC, integration="jira", now=NOW, steps=[*SHARED, *B_ONLY])
    done = await tk.deliver_steps(_db(), case, _ad(adapter), SYNC, [*SHARED, *A_ONLY], now=NOW)
    assert done.rewritten and done.note == tk.STEPS_REWRITTEN
    kind, draft = adapter.drafts[-1]
    assert kind == "rewrite" and _steps_in(draft.description) == [*SHARED, *A_ONLY]
    assert draft.description.endswith(tk.reference_line(tk.correlation_of(case)))
    assert tk.recorded_plan(tk.managed_ticket(case)) == [*SHARED, *A_ONLY]
    # The same steps again: nothing is written, and the note says why.
    done = await tk.deliver_steps(_db(), case, _ad(adapter), SYNC, [*SHARED, *A_ONLY], now=NOW)
    assert not done.rewritten and done.note.startswith("steps: nothing written") and "already lists" in done.note


@pytest.mark.asyncio
async def test_a_body_left_unchanged_says_why() -> None:
    case = _case()
    done = await tk.deliver_steps(_db(), case, _ad(_RewriteAdapter()), SYNC, A_ONLY, now=NOW)
    assert not done.rewritten and "no ticket" in done.note
    adapter = _RewriteAdapter()
    await tk.ensure_ticket(_db(), case, _ad(adapter), SYNC, integration="jira", now=NOW, steps=B_ONLY)
    done = await tk.deliver_steps(_db(), case, _ad(FakeAdapter()), SYNC, A_ONLY, now=NOW)
    assert not done.rewritten and "cannot be rewritten" in done.note
    adapter.rewrite_fail = "Jira refused"
    done = await tk.deliver_steps(_db(), case, _ad(adapter), SYNC, A_ONLY, now=NOW)
    assert not done.rewritten and "refused" in done.note and tk.recorded_plan(tk.managed_ticket(case)) == B_ONLY


@pytest.mark.asyncio
async def test_the_format_rewrite_keeps_the_steps_the_ticket_was_written_with() -> None:
    adapter, case = _RewriteAdapter(), _case()
    await tk.ensure_ticket(_db(), case, _ad(adapter), SYNC, integration="jira", now=NOW, steps=[*SHARED, *A_ONLY])
    ticket = tk.managed_ticket(case)
    assert ticket is not None
    ticket["sync"].pop("body_format")  # a pre-#5688 body, rewritten once
    assert await tk.rewrite_body_once(_db(), case, _ad(adapter), SYNC, now=NOW)
    kind, draft = adapter.drafts[-1]
    # Never the decision's flat list, whose option-only step the person did not choose.
    assert kind == "rewrite" and _steps_in(draft.description) == [*SHARED, *A_ONLY]


SEEDS = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data" / "agent_persona"


@pytest.mark.parametrize(
    "persona", ["ctem-threat-response-orchestrator.md", "ctem-vuln-prioritization-orchestrator.md"]
)
def test_the_seeded_orchestrators_write_per_option_steps(persona: str) -> None:
    text = (SEEDS / persona).read_text(encoding="utf-8")
    assert f"`{tk.STEPS_BY_OPTION_PAYLOAD_KEY}`" in text
    assert f"`{tk.STEPS_PAYLOAD_KEY}` holds only the steps every option shares" in text


def test_the_seeded_coordinator_passes_the_chosen_option_steps() -> None:
    text = (SEEDS / "ctem-remediation-coordinator.md").read_text(encoding="utf-8")
    assert "only when the decision recorded none" not in text
    assert "never a step of another option" in text and "`steps_source`" in text
