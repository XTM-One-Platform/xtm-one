# SPDX-License-Identifier: Apache-2.0

"""#5541: one ticket path for CTEM.

- Routing: an asset with no owner (or an owner with no behaviour) falls back to the case owner
  team's behaviour before the Default; a case with no asset too.
- ``move_case_ticket``: the ticket moves to a named team (old closed with a pointer and retired,
  new with labels, correlation and case link), pinned so the scheduled pass never moves it back,
  idempotent on a re-run.
- ``adopt_case_ticket``: a ticket written outside the sync is brought onto the case by URL
  (labels, correlation, comment with the case link), idempotent on a re-run.
- One ticket format: the title without the severity prefix and without the repeated host; the
  body under Why / Evidence / Steps / Done when, the correlation line last.
- The shared rule is in the guardrails of every seeded CTEM agent.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from app.services.ctem.decisions import gate_order as ctem_gate_order
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticket_state
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.organization.profile import TicketingSync
from tests.test_ctem_ticketing_routed import NOW, FakeAdapter, FakeSession, _case, _profile, wired  # noqa: F401

GROUP_INFRA = "g-i"
GROUP_APPS = "g-a"


class _LabelAdapter(FakeAdapter):
    """A fake tracker that keeps the labels it was asked to add."""

    def __init__(self, prefix: str) -> None:
        super().__init__(prefix)
        self.labels: dict[str, list[str]] = {}

    async def add_labels(self, key: str, labels: list[str]) -> None:
        self.labels.setdefault(key, []).extend(labels)


# --- Routing ------------------------------------------------------------------


def test_an_asset_with_no_owner_routes_to_the_case_owner_team() -> None:
    profile = _profile()
    chosen, reason = tt.target_for(profile, tt.AssetFacts("hyperv.dev"), GROUP_APPS)
    assert chosen is not None and chosen.id == "apps" and reason == "case_owner"
    # No case owner: the Default, as before.
    chosen, reason = tt.target_for(profile, tt.AssetFacts("hyperv.dev"))
    assert chosen is not None and chosen.id == tb.DEFAULT_ID and reason == "default"


def test_the_asset_owner_wins_over_the_case_owner() -> None:
    chosen, reason = tt.target_for(_profile(), tt.AssetFacts("db1", owner_group=GROUP_INFRA), GROUP_APPS)
    assert chosen is not None and chosen.id == "infra" and reason == "owner"


def test_a_case_owner_team_with_no_behaviour_falls_back_to_the_default() -> None:
    chosen, _ = tt.target_for(_profile(), tt.AssetFacts("x"), "g-unknown")
    assert chosen is not None and chosen.id == tb.DEFAULT_ID


def test_a_case_with_no_asset_routes_to_the_case_owner_team() -> None:
    routed = tt.route(_profile(), [], GROUP_INFRA)
    assert [r.target.id for r in routed] == ["infra"] and routed[0].reason == "case_owner"
    assert [r.target.id for r in tt.route(_profile(), [])] == [tb.DEFAULT_ID]


@pytest.mark.asyncio
async def test_the_sync_routes_an_unowned_asset_by_the_case_owner(wired: dict[str, Any]) -> None:  # noqa: F811
    wired["facts"].append(tt.AssetFacts("hyperv.dev"))
    db, case = FakeSession(), _case(owner_group_id=None)
    case.owner_group_id = GROUP_INFRA  # type: ignore[assignment]
    out = await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    assert out.created and [ticket_state.ticket_target(t) for t in tk.managed_tickets(case)] == ["infra"]


# --- Move -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_move_opens_the_named_team_ticket_and_sets_the_old_one_aside(wired: dict[str, Any]) -> None:  # noqa: F811
    wired["facts"].append(tt.AssetFacts("hyperv.dev"))
    db, case = FakeSession(), _case()
    await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    assert [ticket_state.ticket_target(t) for t in tk.managed_tickets(case)] == [tb.DEFAULT_ID]
    out = await tk.move_case_ticket(db, case, _profile(), to="Infra", by_person=True, now=NOW)  # type: ignore[arg-type]
    assert out.action == "moved" and out.created
    infra, default = wired["adapters"]["infra"], wired["adapters"]["default"]
    # The new ticket carries the xtm-ctem label, its own correlation and the case link line.
    draft = infra.drafts[-1]
    assert "xtm-ctem" in draft.labels and draft.correlation.endswith("-infra")
    assert draft.correlation in draft.description
    # The old ticket is closed with a pointer to the new one and retired from the sync.
    assert default.tickets["DEFAULT-1"].status == "cancelled"
    assert "https://t/INFRA-1" in default.comments[-1][1] and "moved to Infra" in default.comments[-1][1]
    assert [ticket_state.ticket_target(t) for t in tk.managed_tickets(case)] == ["infra"]
    assert tk.managed_ticket(case, "infra")["sync"]["pinned"] is True  # type: ignore[index]


@pytest.mark.asyncio
async def test_move_is_idempotent_and_the_scheduled_pass_never_moves_it_back(
    wired: dict[str, Any],  # noqa: F811
) -> None:
    wired["facts"].append(tt.AssetFacts("hyperv.dev"))
    db, case = FakeSession(), _case()
    await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    await tk.move_case_ticket(db, case, _profile(), to="infra", by_person=True, now=NOW)  # type: ignore[arg-type]
    again = await tk.move_case_ticket(db, case, _profile(), to="infra", by_person=True, now=NOW)  # type: ignore[arg-type]
    assert again.code == "already_linked" and len(wired["adapters"]["infra"].drafts) == 1
    # The asset still routes to the Default, yet the pinned ticket stays with infra, past the damping.
    later = NOW + tk.MOVE_DAMPING + timedelta(hours=1)
    await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=later)  # type: ignore[arg-type]
    assert [ticket_state.ticket_target(t) for t in tk.managed_tickets(case)] == ["infra"]
    assert len(wired["adapters"]["default"].drafts) == 1


@pytest.mark.asyncio
async def test_the_pin_survives_a_pull_and_a_push_between_two_routing_passes(
    wired: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_gate(db: Any, case: Any) -> bool:
        return False

    monkeypatch.setattr(ctem_gate_order, "waits_on_gate", _no_gate)
    wired["facts"].append(tt.AssetFacts("hyperv.dev"))
    db, case = FakeSession(), _case()
    await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    await tk.move_case_ticket(db, case, _profile(), to="infra", by_person=True, now=NOW)  # type: ignore[arg-type]
    infra = wired["adapters"]["infra"]
    # The scheduled pull and push rebuild the sync record: the pin and its origin stay on it.
    await tk.pull_ticket_status(db, case, infra, TicketingSync(), now=NOW, target="infra")  # type: ignore[arg-type]
    await tk.push_case_state(db, case, infra, TicketingSync(), now=NOW, target="infra")  # type: ignore[arg-type]
    sync = tk.managed_ticket(case, "infra")["sync"]  # type: ignore[index]
    assert sync["pinned"] is True and sync["moved_from"] == "DEFAULT-1"
    later = NOW + tk.MOVE_DAMPING + timedelta(hours=1)
    await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=later)  # type: ignore[arg-type]
    assert [ticket_state.ticket_target(t) for t in tk.managed_tickets(case)] == ["infra"]
    assert len(wired["adapters"]["default"].drafts) == 1


@pytest.mark.asyncio
async def test_move_names_the_known_teams_when_the_name_is_unknown(wired: dict[str, Any]) -> None:  # noqa: F811
    db, case = FakeSession(), _case()
    out = await tk.move_case_ticket(db, case, _profile(), to="platform team", now=NOW)  # type: ignore[arg-type]
    assert out.code == "unknown_target" and "Infra (infra)" in out.notes[0]


def test_a_behaviour_is_named_by_id_name_or_team_id() -> None:
    profile = _profile()
    assert tk.resolve_behavior(profile, "infra").id == "infra"
    assert tk.resolve_behavior(profile, " APPS ").id == "apps"
    assert tk.resolve_behavior(profile, GROUP_INFRA).id == "infra"
    assert tk.resolve_behavior(profile, "nope") is None


# --- Adopt ----------------------------------------------------------------------


def test_the_ticket_key_of_a_url() -> None:
    assert tk.ticket_key_of("https://github.com/FiligranHQ/platform/issues/4408") == "FiligranHQ/platform#4408"
    assert tk.ticket_key_of("https://acme.atlassian.net/browse/ITS-550") == "ITS-550"
    assert tk.ticket_key_of("ITS-550") == "ITS-550"
    assert tk.ticket_key_of(" owner/name#3 ") == "owner/name#3"


@pytest.mark.asyncio
async def test_adopt_brings_a_hand_written_ticket_onto_the_case(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _LabelAdapter("SEC")
    adapter.tickets["SEC-9"] = tk.RemoteTicket(key="SEC-9", url="https://t/SEC-9", status="open")

    async def _adapter_for(db: Any, *, target: Any = None, repository: str = "") -> Any:
        return adapter

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    db, case = FakeSession(), _case()
    profile = tb.TicketBehaviors(default_behavior=_profile().default_behavior)
    out = await tk.adopt_case_ticket(
        db,  # type: ignore[arg-type]
        case,
        profile,
        reference="SEC-9",
        base_url="https://x.example",
        now=NOW,
    )
    assert out.action == "adopted"
    correlation = tk.correlation_of(case)
    assert adapter.labels["SEC-9"] == ["xtm-ctem"]
    assert f"https://x.example/ctem/cases/{case.id}" in adapter.comments[-1][1]
    assert correlation in adapter.comments[-1][1]
    ticket = tk.managed_ticket(case)
    assert ticket is not None and ticket["key"] == "SEC-9" and ticket["sync"]["pinned"] is True
    # Re-run: nothing written twice.
    again = await tk.adopt_case_ticket(db, case, profile, reference="SEC-9", now=NOW)  # type: ignore[arg-type]
    assert again.code == "already_linked" and len(adapter.comments) == 1


@pytest.mark.asyncio
async def test_adopt_refuses_a_ticket_no_behaviour_can_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _adapter_for(db: Any, *, target: Any = None, repository: str = "") -> Any:
        return FakeAdapter("SEC")  # a Jira tracker: it cannot hold a GitHub issue

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    out = await tk.adopt_case_ticket(
        FakeSession(),  # type: ignore[arg-type]
        _case(),
        _profile(),
        reference="https://github.com/FiligranHQ/platform/issues/4417",
        now=NOW,
    )
    assert out.code == "not_connected" and tk.managed_tickets(_case()) == []


# --- Format ---------------------------------------------------------------------


def test_the_title_drops_the_severity_and_the_repeated_host() -> None:
    case = _case(
        severity="P1",
        title="Close the exposure of kibana.dev.example.io: kibana.dev.example.io answers on 80/tcp",
    )
    draft = tk.draft_of(case, TicketingSync(), provider="jira")
    assert draft.title == "Close the exposure of kibana.dev.example.io"
    # A title whose tail adds a fact keeps it.
    assert tk.ticket_title("Upgrade openssl: three hosts") == "Upgrade openssl: three hosts"
    assert tk.ticket_title("Upgrade openssl") == "Upgrade openssl"


@pytest.mark.parametrize("provider", ["jira", "servicenow", "github"])
def test_the_body_reads_why_steps_done_when_links_on_every_tracker(provider: str) -> None:
    case = _case()
    lines = tk.draft_of(case, TicketingSync(), provider=provider, base_url="https://x.example").description.split("\n")
    order = [lines.index(h) for h in (tk.WHY_HEADING, tk.STEPS_SECTION_HEADING, tk.DONE_WHEN_HEADING, tk.LINKS_HEADING)]
    assert order == sorted(order)
    # #5688: the correlation is the footer alone, never the "keep it" sentence.
    assert lines[-1].startswith(tk.REFERENCE_PREFIX) and not any(tk.REFERENCE_PREFIX in x for x in lines[:-1])
    assert not any("keep it" in x or "Correlation" in x for x in lines)


def test_the_routed_assets_sit_between_steps_and_done_when() -> None:
    case = _case()
    draft = tk.targeted_draft(
        case, tk.draft_of(case, TicketingSync(), provider="jira"), target="infra", asset_lines=[tt.ASSETS_HEADING]
    )
    lines = draft.description.split("\n")
    assert lines.index(tk.STEPS_SECTION_HEADING) < lines.index(tt.ASSETS_HEADING) < lines.index(tk.DONE_WHEN_HEADING)
    assert lines[-1] == tk.reference_line(draft.correlation)


# --- The shared rule ------------------------------------------------------------


def test_every_seeded_ctem_agent_carries_the_one_ticket_path_rule() -> None:
    from app.agents.builtin_agents import BUILTIN_AGENTS, CTEM_SEED_GUARDRAILS, CTEM_TICKET_PATH_RULE

    assert CTEM_TICKET_PATH_RULE in CTEM_SEED_GUARDRAILS
    for agent in BUILTIN_AGENTS:
        if "ctem" in (agent.get("tags") or []):
            assert "sync_ctem_case_ticket" in (agent.get("guardrails") or ""), agent["slug"]
