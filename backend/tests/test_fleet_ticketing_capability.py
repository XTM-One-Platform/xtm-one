# SPDX-License-Identifier: Apache-2.0

"""The fleet Ticketing capability follows the named ticketing targets (#5153).

The Ticketing slot of every member that has one is always bound from the
targets' integrations (the legacy single target counts as the default target),
shown read-only on the fleet page (``managed_by``) and refused to a hand write;
with no target at all it is managed with nothing bound (Not configured), never
a free bind.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_ticketing_targets as tt
from app.services import fleet_capability_slots as slots
from app.services.fleet_capability_slots import IntegrationRef, SlotBindingRefusedError
from app.services.organization.profile import NamedTicketingTarget, TicketingRule, TicketingTarget

_CATALOG = {
    "jira": {"integration_types": ["ticketing"]},
    "servicenow": {"integration_types": ["itsm", "ticketing"]},
    "github": {"integration_types": ["repository"]},
    "chat": {"integration_types": ["messaging"]},
}
J1 = "11111111-1111-4111-8111-111111111111"
J2 = "22222222-2222-4222-8222-222222222222"
GH = "33333333-3333-4333-8333-333333333333"


def _ticketing(*targets: NamedTicketingTarget, legacy: str = "", rules: list[TicketingRule] | None = None) -> Any:
    return TicketingTarget(
        integration=legacy, project="OPS" if legacy else "", targets=list(targets), rules=rules or []
    )


def _ref(iid: str, provider: str, *, company: bool = True) -> IntegrationRef:
    return IntegrationRef(integration_id=iid, provider=provider, name=f"{provider}-{iid[:4]}", company_managed=company)


def test_the_legacy_target_alone_manages_the_slot_as_the_default_target() -> None:
    managed = slots.ticketing_managed(_ticketing(legacy=J1))["ticketing"]
    assert managed.by == slots.MANAGED_BY_TICKETING_TARGETS
    assert managed.integration_ids == (J1,)
    slots.check_not_managed("ticketing", {})


@pytest.mark.parametrize("ticketing", [None, TicketingTarget()], ids=["no profile", "empty ticketing"])
def test_no_target_no_rule_managed_by_ticketing_targets_bound_empty(ticketing: Any) -> None:
    managed = slots.ticketing_managed(ticketing)
    assert managed["ticketing"].by == slots.MANAGED_BY_TICKETING_TARGETS
    assert managed["ticketing"].integration_ids == ()
    with pytest.raises(SlotBindingRefusedError):
        slots.check_not_managed("ticketing", managed)
    # A company-managed Jira is connected: still no candidate, never a free bind.
    states = slots.slot_states("Mobilization", {}, [_ref(J1, "jira")], _CATALOG, managed=managed)
    slot = next(s for s in states if s.capability == "ticketing")
    assert slot.managed_by == "ticketing_targets"
    assert slot.bound == [] and slot.candidates == [] and slot.blocked == []
    member = slots.TypeMember(
        member_id="m", agent_id="a", name="n", role_label="Mobilization", can_edit=True, bound=[], custom=False
    )
    row = next(t for t in slots.type_states([(member, states)]) if t.capability == "ticketing")
    assert row.managed_by == "ticketing_targets"
    assert row.choice == [] and row.blocked == []


def test_named_targets_manage_the_slot_with_their_integrations_legacy_first_once_each() -> None:
    ticketing = _ticketing(
        NamedTicketingTarget(id="infra", integration=J2, project="INFRA"),
        NamedTicketingTarget(id="code", integration=GH, repository_mode="finding"),
        NamedTicketingTarget(id="infra-2", integration=J2, project="NET"),
        legacy=J1,
    )
    managed = slots.ticketing_managed(ticketing)["ticketing"]
    assert managed.by == slots.MANAGED_BY_TICKETING_TARGETS
    assert managed.integration_ids == (J1, J2, GH)


def test_a_hand_write_on_a_managed_slot_is_refused_and_others_are_not() -> None:
    managed = slots.ticketing_managed(_ticketing(NamedTicketingTarget(id="infra", integration=J2)))
    with pytest.raises(SlotBindingRefusedError) as refused:
        slots.check_not_managed("ticketing", managed)
    assert refused.value.status_code == 409
    assert "Ticketing targets" in refused.value.detail
    slots.check_not_managed("notification", managed)


def test_the_managed_slot_shows_the_targets_bound_read_only_with_no_candidate() -> None:
    managed = slots.ticketing_managed(
        _ticketing(NamedTicketingTarget(id="code", integration=GH), NamedTicketingTarget(id="ops", integration=J1))
    )
    bindings = {"github": [GH], "jira": [J1]}
    connected = [_ref(GH, "github"), _ref(J1, "jira"), _ref(J2, "jira")]
    states = {
        s.capability: s for s in slots.slot_states("Mobilization", bindings, connected, _CATALOG, managed=managed)
    }
    ticketing = states["ticketing"]
    assert ticketing.managed_by == "ticketing_targets"
    assert ticketing.state == slots.SLOT_FILLED
    assert [b.integration_id for b in ticketing.bound] == [GH, J1]
    assert ticketing.candidates == [] and ticketing.blocked == []
    assert states["notification"].managed_by is None


def test_a_managed_slot_whose_member_holds_nothing_reads_unavailable_and_the_type_row_is_managed() -> None:
    managed = slots.ticketing_managed(_ticketing(NamedTicketingTarget(id="ops", integration=J1)))
    states = slots.slot_states("Mobilization", {}, [_ref(J1, "jira")], _CATALOG, managed=managed)
    ticketing = next(s for s in states if s.capability == "ticketing")
    assert ticketing.state == slots.SLOT_UNAVAILABLE
    member = slots.TypeMember(
        member_id="m", agent_id="a", name="n", role_label="Mobilization", can_edit=True, bound=[], custom=False
    )
    types = {t.capability: t for t in slots.type_states([(member, states)])}
    assert types["ticketing"].managed_by == "ticketing_targets"
    assert types["notification"].managed_by is None


def test_a_personal_target_on_a_company_managed_agent_is_blocked_and_the_row_reads_not_usable() -> None:
    # UX r1 B3 of #5199: never a silent "None connected" when the targets' integrations are personal.
    managed = slots.ticketing_managed(_ticketing(NamedTicketingTarget(id="ops", integration=J2)))
    connected = [_ref(J2, "jira", company=False)]
    states = slots.slot_states("Mobilization", {}, connected, _CATALOG, company_managed_only=True, managed=managed)
    ticketing = next(s for s in states if s.capability == "ticketing")
    assert ticketing.state == slots.SLOT_UNAVAILABLE
    assert [(b.integration_id, b.reason) for b in ticketing.blocked] == [(J2, slots.BLOCKED_NOT_COMPANY_MANAGED)]
    member = slots.TypeMember(
        member_id="m", agent_id="a", name="n", role_label="Mobilization", can_edit=True, bound=[], custom=False
    )
    row = next(t for t in slots.type_states([(member, states)]) if t.capability == "ticketing")
    assert row.state == slots.TYPE_NOT_USABLE
    assert [b.integration_id for b in row.blocked] == [J2]
    # A personal agent takes it: nothing blocked.
    personal = slots.slot_states("Mobilization", {}, connected, _CATALOG, managed=managed)
    assert next(s for s in personal if s.capability == "ticketing").blocked == []


def test_rebinding_keeps_only_the_targets_on_ticketing_providers_and_adds_github() -> None:
    bindings = {"jira": [J1, J2], "chat": ["c1"], "github": ["other-repo-binding"]}
    out, skipped = slots.ticketing_bindings(bindings, [_ref(J2, "jira"), _ref(GH, "github")], _CATALOG)
    assert out == {"jira": [J2], "chat": ["c1"], "github": sorted(["other-repo-binding", GH])}
    assert skipped == []


def test_a_company_managed_agent_skips_a_personal_target() -> None:
    out, skipped = slots.ticketing_bindings(
        {"jira": [J1]}, [_ref(J2, "jira", company=False)], _CATALOG, company_managed_only=True
    )
    assert out == {}
    assert [s.integration_id for s in skipped] == [J2]


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    """Answers the three reads of the rebind in order: integrations, fleet members, agents."""

    def __init__(self, *answers: list[Any]) -> None:
        self._answers = list(answers)
        self.reads = 0

    async def execute(self, _query: Any) -> _Result:
        self.reads += 1
        return _Result(self._answers.pop(0))


async def test_rebind_writes_every_ticketing_member_and_leaves_the_rest() -> None:
    integrations = [
        SimpleNamespace(id=J2, provider="jira", name="Infra Jira", is_company_managed=True),
        SimpleNamespace(id=GH, provider="github", name="GitHub", is_company_managed=False),
    ]
    mobilization = SimpleNamespace(role_label="Mobilization", agent_id="a1")
    hunt = SimpleNamespace(role_label="Hunt", agent_id="a2")
    agent = SimpleNamespace(id="a1", name="Mobilization", integration_bindings={"jira": [J1]}, is_company_managed=True)
    db = _Db(integrations, [mobilization, hunt], [agent])
    ticketing = _ticketing(
        NamedTicketingTarget(id="infra", integration=J2, project="INFRA"),
        NamedTicketingTarget(id="code", integration=GH, repository_mode="finding"),
    )
    done = await tt.rebind_ticketing_capability(db, ticketing)
    assert agent.integration_bindings == {"jira": [J2]}
    assert done.agents == ["a1"]
    assert done.skipped == [("Mobilization", "GitHub")]


async def test_rebind_without_any_target_removes_the_ticketing_bindings_and_keeps_the_rest() -> None:
    agent = SimpleNamespace(
        id="a1", name="M", integration_bindings={"jira": [J1], "chat": ["c1"]}, is_company_managed=False
    )
    # No target: no integration read, then the members and the agents.
    db = _Db([SimpleNamespace(role_label="Mobilization", agent_id="a1")], [agent])
    done = await tt.rebind_ticketing_capability(db, TicketingTarget())
    assert db.reads == 2
    assert agent.integration_bindings == {"chat": ["c1"]}
    assert done.agents == ["a1"]


async def test_the_legacy_target_alone_rebinds_the_slot_to_it() -> None:
    agent = SimpleNamespace(id="a1", name="M", integration_bindings={"jira": [J2]}, is_company_managed=False)
    db = _Db(
        [SimpleNamespace(id=J1, provider="jira", name="Ops", is_company_managed=False)],
        [SimpleNamespace(role_label="Mobilization", agent_id="a1")],
        [agent],
    )
    done = await tt.rebind_ticketing_capability(db, _ticketing(legacy=J1))
    assert agent.integration_bindings == {"jira": [J1]}
    assert done.agents == ["a1"]


async def test_a_rule_alone_manages_the_slot_from_the_legacy_target() -> None:
    ticketing = _ticketing(legacy=J1, rules=[TicketingRule(target="default", asset_type="host")])
    agent = SimpleNamespace(id="a1", name="M", integration_bindings={"jira": [J2]}, is_company_managed=False)
    db = _Db(
        [SimpleNamespace(id=J1, provider="jira", name="Ops", is_company_managed=False)],
        [SimpleNamespace(role_label="Mobilization", agent_id="a1")],
        [agent],
    )
    done = await tt.rebind_ticketing_capability(db, ticketing)
    assert agent.integration_bindings == {"jira": [J1]}
    assert done.agents == ["a1"]


@pytest.mark.parametrize(
    "before", [None, {}, {"owned_domains": []}, {"ticketing": TicketingTarget().model_dump(mode="json")}]
)
async def test_a_save_that_leaves_the_ticketing_alone_rebinds_nothing(
    monkeypatch: pytest.MonkeyPatch, before: Any
) -> None:
    """A stored version with no ticketing section equals the default one: no rebind, no query."""
    from app.api.v1 import organization_context as api
    from app.services.organization import profile as oc

    calls: list[Any] = []

    async def rebind(_db: Any, ticketing: Any) -> None:
        calls.append(ticketing)

    monkeypatch.setattr(tt, "rebind_ticketing_capability", rebind)
    await api._rebind_ticketing(object(), before, oc.parse_profile({"owned_domains": ["example.com"]}))
    assert calls == []


async def test_a_save_that_changes_the_ticketing_rebinds_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import organization_context as api
    from app.services.organization import profile as oc

    calls: list[Any] = []

    async def rebind(_db: Any, ticketing: Any) -> None:
        calls.append(ticketing)

    monkeypatch.setattr(tt, "rebind_ticketing_capability", rebind)
    profile = oc.parse_profile({}).model_copy(update={"ticketing": _ticketing(legacy=J1)})
    await api._rebind_ticketing(object(), {}, profile)
    assert len(calls) == 1
