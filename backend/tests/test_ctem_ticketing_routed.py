# SPDX-License-Identifier: Apache-2.0

"""The sync across ticket behaviours (#5153, #5258): one ticket per (case, behaviour), the move, the re-test."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticket_state
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt

NOW = datetime(2026, 12, 12, 14, 0, tzinfo=UTC)
LEGACY = "11111111-1111-1111-1111-111111111111"


class FakeSession:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        """#6871: the creation is committed before the tracker is called."""

    async def get(self, *_args: Any, **_options: Any) -> None:
        """#6871: the case is read again once the tracker answered."""


class FakeAdapter:
    provider = "jira"

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.tickets: dict[str, tk.RemoteTicket] = {}
        self.by_correlation: dict[str, str] = {}
        self.drafts: list[tk.TicketDraft] = []
        self.comments: list[tuple[str, str]] = []
        self.attached: list[tuple[str, str]] = []

    async def find_all(self, references: list[str], *, since: Any = None) -> list[Any]:
        keys = [self.by_correlation[r] for r in references if r in self.by_correlation]
        return [self.tickets[key] for key in keys if key in self.tickets]

    async def create(self, draft: tk.TicketDraft) -> tk.RemoteTicket:
        self.drafts.append(draft)
        key = f"{self.prefix}-{len(self.drafts)}"
        ticket = tk.RemoteTicket(key=key, url=f"https://t/{key}", status="open", external_status="To Do")
        self.tickets[key] = ticket
        self.by_correlation[draft.correlation] = key
        return ticket

    async def update(self, key: str, draft: tk.TicketDraft, *, status: str | None = None) -> tk.RemoteTicket:
        if status:
            self.tickets[key] = tk.RemoteTicket(key=key, url=self.tickets[key].url, status=status)
        return self.tickets[key]

    async def comment(self, key: str, text: str) -> None:
        self.comments.append((key, text))

    async def attach(self, key: str, filename: str, text: str) -> None:
        self.attached.append((key, text))

    async def read_status(self, key: str) -> tk.RemoteTicket:
        return self.tickets[key]


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Upgrade openssl",
        remediation_kind="close_exposure",
        keys=["k"],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        trigger_path="new_exposure",
        risk_scenario_ids=[],
        severity="P1",
        sla_due_at=NOW + timedelta(hours=24),
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=True,
        resolution_kind=None,
        fixed_version=None,
    )
    base.update(kw)
    return CtemCase(**base)


def _team(slug: str, group: str, project: str) -> tb.Behavior:
    return tb.Behavior(
        id=slug,
        row_id=uuid.uuid4(),
        name=slug.title(),
        is_default=False,
        owner_group=group,
        integration="jira-2",
        project=project,
    )


def _profile() -> tb.TicketBehaviors:
    """The Default on SEC, the infra team on INFRA, the apps team on APPS."""
    default = tb.Behavior(
        id=tb.DEFAULT_ID, row_id=uuid.uuid4(), name="Default", is_default=True, integration=LEGACY, project="SEC"
    )
    return tb.TicketBehaviors(
        default_behavior=default, teams=(_team("apps", "g-a", "APPS"), _team("infra", "g-i", "INFRA"))
    )


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    adapters: dict[str, FakeAdapter] = {}
    facts: list[tt.AssetFacts] = []

    async def _adapter_for(db: Any, *, target: Any = None, repository: str = "") -> Any:
        tid = getattr(target, "id", "default")
        return adapters.setdefault(tid, FakeAdapter(tid.upper()))

    async def _facts(db: Any, case: Any) -> list[tt.AssetFacts]:
        return list(facts)

    async def _no_gate(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    monkeypatch.setattr(tt, "case_asset_facts", _facts)
    monkeypatch.setattr(tk, "_gate_create", _no_gate)
    return {"adapters": adapters, "facts": facts}


@pytest.mark.asyncio
async def test_one_ticket_per_target_never_per_asset_with_182_assets(wired: dict[str, Any]) -> None:
    hosts = [tt.AssetFacts(f"host-{i:03}", owner_group="g-i", owner_label="Infra team") for i in range(170)]
    apps = [tt.AssetFacts(f"app-{i:02}", owner_group="g-a") for i in range(12)]
    wired["facts"].extend([*hosts, *apps])
    db, case = FakeSession(), _case()
    out = await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    assert out.action == "created" and out.created
    infra, apps_adapter = wired["adapters"]["infra"], wired["adapters"]["apps"]
    assert len(infra.drafts) == 1 and len(apps_adapter.drafts) == 1
    assert "default" not in wired["adapters"] or not wired["adapters"]["default"].drafts
    body = infra.drafts[0].description
    assert tt.ASSETS_HEADING in body and "120 more assets, listed on the case (170 in all)." in body
    assert len(infra.attached) == 1 and infra.attached[0][1].count("\n") == 171
    assert apps_adapter.attached == []
    # Each target's ticket carries its own correlation; the description names it.
    assert infra.drafts[0].correlation.endswith("-infra") and infra.drafts[0].correlation in body
    assert {ticket_state.ticket_target(t) for t in tk.managed_tickets(case)} == {"infra", "apps"}
    # A replay opens nothing more.
    again = await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    assert not again.created and len(infra.drafts) == 1 and len(apps_adapter.drafts) == 1


@pytest.mark.asyncio
async def test_the_legacy_default_keeps_the_case_correlation_so_migration_opens_no_second_ticket(
    wired: dict[str, Any],
) -> None:
    wired["facts"].append(tt.AssetFacts("laptop", asset_type="host"))
    db, case = FakeSession(), _case()
    legacy = FakeAdapter("SEC")
    # A ticket opened before a team behaviour existed, found by the case's own correlation.
    await legacy.create(tk.draft_of(case, _profile().default_behavior.sync, provider="jira"))  # type: ignore[union-attr]
    wired["adapters"]["default"] = legacy
    out = await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    assert not out.created and len(legacy.drafts) == 1
    ticket = tk.managed_ticket(case, "default")
    assert ticket is not None and ticket["key"] == "SEC-1" and "target" not in ticket["sync"]


@pytest.mark.asyncio
async def test_retest_waits_until_every_ticket_of_the_case_is_done(wired: dict[str, Any]) -> None:
    wired["facts"].extend([tt.AssetFacts("db1", owner_group="g-i"), tt.AssetFacts("web", owner_group="g-a")])
    db, case = FakeSession(), _case()
    await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    infra, apps = wired["adapters"]["infra"], wired["adapters"]["apps"]
    infra.tickets["INFRA-1"] = tk.RemoteTicket(key="INFRA-1", url="u", status="done")
    first = await tk.sync_case_routed(db, case, _profile(), now=NOW)  # type: ignore[arg-type]
    assert not first.retest_requested
    apps.tickets["APPS-1"] = tk.RemoteTicket(key="APPS-1", url="u", status="done")
    second = await tk.sync_case_routed(db, case, _profile(), now=NOW)  # type: ignore[arg-type]
    assert second.retest_requested and tk.every_ticket_done(case)


@pytest.mark.asyncio
async def test_an_owner_change_closes_the_old_ticket_as_moved_with_a_link_after_the_damping(
    wired: dict[str, Any],
) -> None:
    wired["facts"].append(tt.AssetFacts("db1", owner_group="g-i"))
    db, case = FakeSession(), _case()
    await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    # The asset's owner changed: it now routes to the apps team's behaviour.
    wired["facts"][:] = [tt.AssetFacts("db1", owner_group="g-a")]
    soon = NOW + timedelta(hours=1)
    damped = await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=soon)  # type: ignore[arg-type]
    assert tk.managed_ticket(case, "infra") is not None, "within the damping the old ticket stays"
    assert damped.created
    later = NOW + tk.MOVE_DAMPING + timedelta(minutes=1)
    await tk.sync_case_routed(db, case, _profile(), now=later)  # type: ignore[arg-type]
    infra = wired["adapters"]["infra"]
    assert tk.managed_ticket(case, "infra") is None
    assert infra.tickets["INFRA-1"].status == "cancelled"
    assert infra.comments and "https://t/APPS-1" in infra.comments[-1][1]
    retired = next(t for t in case.tickets if t["key"] == "INFRA-1")
    assert retired["sync"]["retired_reason"].startswith("moved")


@pytest.mark.asyncio
async def test_the_scheduled_pass_keeps_the_old_ticket_until_the_new_target_has_one(
    wired: dict[str, Any],
) -> None:
    wired["facts"].append(tt.AssetFacts("db1", owner_group="g-i"))
    db, case = FakeSession(), _case()
    await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=NOW)  # type: ignore[arg-type]
    # The asset's owner changed; only scheduled passes (no create) run afterwards.
    wired["facts"][:] = [tt.AssetFacts("db1", owner_group="g-a")]
    later = NOW + tk.MOVE_DAMPING + timedelta(minutes=1)
    out = await tk.sync_case_routed(db, case, _profile(), now=later)  # type: ignore[arg-type]
    infra = wired["adapters"]["infra"]
    assert tk.managed_ticket(case, "infra") is not None
    assert infra.tickets["INFRA-1"].status != "cancelled" and not infra.comments
    assert any("INFRA-1 kept: no ticket yet on apps" in n for n in out.notes)
    # Once the new target's ticket exists, the old one moves with a link to it.
    await tk.sync_case_routed(db, case, _profile(), create=True, by_person=True, now=later)  # type: ignore[arg-type]
    assert tk.managed_ticket(case, "infra") is None
    assert infra.tickets["INFRA-1"].status == "cancelled"
    assert "https://t/APPS-1" in infra.comments[-1][1]


@pytest.mark.asyncio
async def test_no_create_without_the_gate_call(wired: dict[str, Any]) -> None:
    wired["facts"].append(tt.AssetFacts("db1", owner_group="g-i"))
    db, case = FakeSession(), _case()
    out = await tk.sync_case_routed(db, case, _profile(), now=NOW)  # type: ignore[arg-type]
    assert not out.created and tk.managed_tickets(case) == []


def test_routing_applies_only_once_a_team_behaviour_exists() -> None:
    assert not tt.uses_team_behaviors(tb.TicketBehaviors(default_behavior=_profile().default_behavior))
    assert tt.uses_team_behaviors(_profile())


def test_targeted_draft_lists_the_routed_assets_and_its_own_correlation() -> None:
    case = _case()
    draft = tk.draft_of(case, _profile().default_behavior.sync, provider="jira")  # type: ignore[union-attr]
    lines, _ = tt.assets_block([tt.AssetFacts("a", owner_label="Ops"), tt.AssetFacts("b")])
    out = tk.targeted_draft(case, draft, target="infra", asset_lines=lines)
    assert out.correlation == f"{tk.correlation_of(case)}-infra"
    assert "- **Ops** (1): a" in out.description and "- **No owner** (1): b" in out.description
    assert out.description.endswith(tk.reference_line(out.correlation))
    legacy = tk.targeted_draft(case, draft, target="default")
    assert legacy.correlation == tk.correlation_of(case)
