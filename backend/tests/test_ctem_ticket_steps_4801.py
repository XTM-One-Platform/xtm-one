# SPDX-License-Identifier: Apache-2.0
"""#4801: the Mobilize ticket carries the remediation steps the person approved.

- ``draft_of`` writes the steps numbered, in order, under ``STEPS_HEADING``, after the
  preconditions and before the header lines, for Jira and ServiceNow.
- No steps: the description is the one written before (no empty heading).
- Steps past the provider's description limit are cut, the case link and correlation kept.
- ``ensure_ticket`` (create) and ``relink_ticket`` (recreate) carry them; a plain sync never
  writes a description (ServiceNow's update leaves it, as Jira's does).
- ``steps_of_decision`` reads the chosen option's ``steps``, then the payload's ``remediation_steps``.
- A creation that failed after the decision keeps its preconditions and steps on the pending
  entry, and the scheduled retry of ``sync_case`` opens the ticket with them (review of #4824).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.servicenow import ticketing as sn_tk
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_ticketing import NOW, SYNC, FakeAdapter, FakeSession, _case

STEPS = ["Upgrade 7-Zip to 24.09 on host-1", "Reboot host-1", "Run the re-test scenario"]


class _DraftAdapter(FakeAdapter):
    """A fake adapter that keeps every draft it was given."""

    def __init__(self, provider: str = "jira") -> None:
        super().__init__()
        self.provider = provider
        self.drafts: list[tuple[str, tk.TicketDraft]] = []

    async def create(self, draft: tk.TicketDraft):
        self.drafts.append(("create", draft))
        return await super().create(draft)

    async def update(self, key: str, draft: tk.TicketDraft, *, status: str | None = None):
        self.drafts.append(("update", draft))
        return await super().update(key, draft, status=status)


@pytest.fixture(autouse=True)
def _no_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import case_versions as ctem_case_versions

    async def _assets(_db: Any, _case: Any) -> None:
        return None

    monkeypatch.setattr(ctem_case_versions, "ticket_assets", _assets)


@pytest.mark.parametrize("provider", ["jira", "servicenow"])
def test_the_steps_come_in_order_under_the_heading(provider: str) -> None:
    case = _case(severity="P2")
    draft = tk.draft_of(
        case, SYNC, provider=provider, preconditions=["take a backup"], steps=STEPS, base_url="https://x.example"
    )
    lines = draft.description.splitlines()
    # #5541, #5688: summary, Why / Steps / Done when / Links; the approved steps follow the preconditions
    # under Steps, numbered, with no fix line above them (#6608).
    assert lines[0].startswith("**Severity:**") and lines[2] == tk.WHY_HEADING and lines[4] == case.title
    at = lines.index(tk.STEPS_SECTION_HEADING)
    assert lines[at + 2].startswith("**Before applying**")
    assert lines[at + 4] == tk.STEPS_HEADING
    assert lines[at + 5 : at + 8] == [f"{n}. {s}" for n, s in enumerate(STEPS, 1)]
    assert lines[-1] == tk.reference_line(tk.correlation_of(case))
    assert f"- [{tk.CASE_LINK_TEXT}](https://x.example/ctem/cases/{case.id})" in lines


def test_no_steps_leaves_the_description_unchanged() -> None:
    case = _case()
    plain = tk.draft_of(case, SYNC, provider="jira").description
    assert tk.STEPS_HEADING not in plain
    assert tk.draft_of(case, SYNC, steps=[], provider="jira").description == plain
    assert tk.draft_of(case, SYNC, steps=tk.clean_steps(["", "  "]), provider="jira").description == plain


@pytest.mark.parametrize("provider", ["jira", "servicenow"])
def test_steps_past_the_limit_are_cut_and_the_case_link_kept(provider: str) -> None:
    case = _case()
    limit = contract.ticketing_provider(provider).description_limit
    long_steps = [f"step {n} " + "x" * 990 for n in range(30)]
    if provider == "jira":  # 30 steps of 1,000 characters fit in Jira: lower its limit for the test.
        limit = 8000
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(contract.ticketing_provider(provider), "description_limit", limit)
        draft = tk.draft_of(case, SYNC, provider=provider, steps=long_steps, base_url="https://x.example")
    assert len(draft.description) <= limit
    lines = draft.description.splitlines()
    assert tk.STEPS_HEADING in lines and "1. step 0 " + "x" * 10 in draft.description
    assert tk.STEPS_CUT_LINE in lines
    assert any(line.startswith(f"- [{tk.CASE_LINK_TEXT}](https://x.example/") for line in lines)
    assert lines[-1].startswith(tk.REFERENCE_PREFIX)


def test_clean_steps_reads_a_list_or_a_text() -> None:
    assert tk.clean_steps(["1. Upgrade", "- Reboot", " ", 3]) == ["Upgrade", "Reboot"]
    assert tk.clean_steps("1) Upgrade\n\n* Reboot  now") == ["Upgrade", "Reboot now"]
    assert tk.clean_steps(None) == [] and tk.clean_steps({"a": 1}) == []
    # #6870: nothing is cut here, neither a step nor the list: before, 30 steps of 1,000 characters without a word.
    whole = [f"s{n} " + "x" * 2000 for n in range(99)]
    assert tk.clean_steps(whole) == whole


def test_steps_of_decision_prefers_the_chosen_option() -> None:
    ask = {"options": [{"key": "A", "label": "Patch", "steps": ["Patch it"]}, {"key": "B", "label": "Pilot first"}]}
    payload = {tk.STEPS_PAYLOAD_KEY: ["Recorded step"]}
    assert tk.steps_of_decision(payload, ask, "a") == ["Patch it"]
    assert tk.steps_of_decision(payload, ask, "B") == ["Recorded step"]
    # #6637: an answer in the person's own words approves no step by itself; before, it returned the flat list. The
    # agent that reads a yes names the decision and passes the steps (test_ctem_ticket_mobilize_approval_6637).
    assert tk.steps_of_decision(payload, ask, None) == []
    assert tk.steps_of_decision(None, None, None) == []


@pytest.mark.asyncio
async def test_create_carries_the_steps_and_a_plain_sync_does_not() -> None:
    adapter, case = _DraftAdapter(), _case()
    await tk.ensure_ticket(FakeSession(), case, adapter, SYNC, integration="jira", now=NOW, steps=STEPS)
    kind, created = adapter.drafts[-1]
    assert kind == "create" and tk.STEPS_HEADING in created.description
    case.state = "resolved"
    await tk.push_case_state(FakeSession(), case, adapter, SYNC, now=NOW)
    kind, pushed = adapter.drafts[-1]
    assert kind == "update" and tk.STEPS_HEADING not in pushed.description


@pytest.mark.asyncio
async def test_recreate_carries_the_steps() -> None:
    adapter, case = _DraftAdapter(), _case()
    await tk.ensure_ticket(FakeSession(), case, adapter, SYNC, integration="jira", now=NOW)
    outcome = await tk.relink_ticket(
        FakeSession(), case, adapter, SYNC, integration="jira", now=NOW, by_person=True, steps=STEPS
    )
    assert outcome.action in {"created", "relinked"}
    creates = [d for k, d in adapter.drafts if k == "create"]
    assert tk.STEPS_HEADING not in creates[0].description
    if outcome.action == "created":
        assert tk.STEPS_HEADING in creates[-1].description


@pytest.mark.asyncio
async def test_the_pending_creation_retry_carries_the_steps_and_preconditions() -> None:
    from datetime import timedelta

    adapter, case = _DraftAdapter(), _case()
    adapter.fail = "Jira is down"
    first = await tk.sync_case(
        FakeSession(),
        case,
        adapter,
        SYNC,
        integration="jira",
        now=NOW,
        create=True,
        by_person=True,
        preconditions=["take a backup"],
        steps=STEPS,
    )
    pending = tk.pending_creation(case)
    assert first.error and pending is not None
    assert tk.pending_plan(pending) == (["take a backup"], STEPS)
    # The system is back: the scheduled pass (no create, no steps given) retries with the approved plan.
    adapter.fail = None
    retried = await tk.sync_case(FakeSession(), case, adapter, SYNC, integration="jira", now=NOW + timedelta(hours=1))
    assert retried.created and tk.pending_creation(case) is None
    kind, created = adapter.drafts[-1]
    lines = created.description.splitlines()
    at = lines.index(tk.STEPS_SECTION_HEADING)
    assert kind == "create" and lines[at + 2].startswith("**Before applying**") and "take a backup" in lines[at + 2]
    assert lines[at + 4] == tk.STEPS_HEADING
    assert lines[at + 5 : at + 8] == [f"{n}. {s}" for n, s in enumerate(STEPS, 1)]


def test_a_pending_entry_without_a_plan_retries_as_before() -> None:
    assert tk.pending_plan({"sync": {"pending_create": True}}) == ([], [])


@pytest.mark.asyncio
async def test_servicenow_update_leaves_the_description() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    adapter = sn_tk.ServiceNowAdapter("https://sn.example", {}, "incident")

    async def _call(method: str, url: str, action: str, **kwargs: Any) -> Any:
        calls.append((method, kwargs))
        return {"sys_id": "1", "number": "INC1", "state": "1"}

    async def _sys_id(_key: str) -> str:
        return "1"

    adapter._call = _call  # type: ignore[method-assign]
    adapter._sys_id = _sys_id  # type: ignore[method-assign]
    await adapter.update("INC1", tk.draft_of(_case(), SYNC, provider="servicenow", steps=STEPS))
    assert "description" not in calls[-1][1]["json"]
    await adapter.create(tk.draft_of(_case(), SYNC, provider="servicenow", steps=STEPS))
    # #5688: ServiceNow gets the body as plain text, the heading in capitals.
    assert "REMEDIATION STEPS (APPROVED AT MOBILIZE)" in calls[-1][1]["json"]["description"]
