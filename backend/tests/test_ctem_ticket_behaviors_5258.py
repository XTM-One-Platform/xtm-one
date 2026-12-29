# SPDX-License-Identifier: Apache-2.0

"""One ticket behaviour per team plus one Default (#5258): routing, correlation and the migration's mapping."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest

from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.organization.profile import TicketingSync

JIRA = str(uuid.uuid4())
SNOW = str(uuid.uuid4())
TEAM_A = str(uuid.uuid4())
TEAM_B = str(uuid.uuid4())


def _migration():
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "t5258tbeh01_ticket_behaviors_per_team.py"
    spec = importlib.util.spec_from_file_location("t5258tbeh01", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _behaviors(*, default_integration: str = JIRA, teams: tuple[tb.Behavior, ...] = ()) -> tb.TicketBehaviors:
    default = tb.Behavior(
        id=tb.DEFAULT_ID,
        row_id=uuid.uuid4(),
        name="Default",
        is_default=True,
        integration=default_integration,
        project="ITS",
    )
    return tb.TicketBehaviors(default_behavior=default, teams=teams)


def _team(group: str, slug: str, integration: str = SNOW) -> tb.Behavior:
    return tb.Behavior(
        id=slug,
        row_id=uuid.uuid4(),
        name=slug,
        is_default=False,
        owner_group=group,
        integration=integration,
        project="G",
    )


# --- routing --------------------------------------------------------------------


def test_an_asset_of_a_team_with_a_behaviour_routes_to_it_else_default() -> None:
    behaviors = _behaviors(teams=(_team(TEAM_A, "net"),))
    routed = tt.route(
        behaviors,
        [tt.AssetFacts(name="h1", owner_group=TEAM_A), tt.AssetFacts(name="h2", owner_group=TEAM_B)],
    )
    assert [(r.target.id, r.reason, [a.name for a in r.assets]) for r in routed] == [
        ("net", "owner", ["h1"]),
        (tb.DEFAULT_ID, "default", ["h2"]),
    ]


def test_an_empty_default_opens_no_ticket() -> None:
    behaviors = _behaviors(default_integration="")
    assert behaviors.default() is None
    assert tt.route(behaviors, []) == []
    assert tt.route(behaviors, [tt.AssetFacts(name="h1")]) == []
    assert not behaviors.any_configured


def test_a_team_behaviour_with_no_integration_falls_back_to_default() -> None:
    behaviors = _behaviors(teams=(_team(TEAM_A, "net", integration=""),))
    chosen, reason = tt.target_for(behaviors, tt.AssetFacts(name="h1", owner_group=TEAM_A))
    assert chosen is not None and chosen.id == tb.DEFAULT_ID and reason == "default"


def test_routing_applies_only_with_a_configured_team_behaviour() -> None:
    assert not tt.uses_team_behaviors(_behaviors())
    assert tt.uses_team_behaviors(_behaviors(teams=(_team(TEAM_A, "net"),)))


def test_the_default_keeps_the_case_correlation_a_team_suffixes_it() -> None:
    assert tt.correlation_for("xtm-ctem-abc", tb.DEFAULT_ID) == "xtm-ctem-abc"
    assert tt.correlation_for("xtm-ctem-abc", "net") == "xtm-ctem-abc-net"


def test_an_inbound_event_maps_with_its_integration_behaviour_default_first() -> None:
    behaviors = _behaviors(teams=(_team(TEAM_A, "net", integration=JIRA),))
    found = behaviors.by_integration(JIRA)
    assert found is not None and found.is_default


# --- the save contract ------------------------------------------------------------


def test_an_empty_default_saves_and_a_half_target_is_refused() -> None:
    tb._validate(tb.TicketBehaviorFields(), is_default=True)
    with pytest.raises(tb.BehaviorError) as no_project:
        tb._validate(tb.TicketBehaviorFields(integration=JIRA), is_default=True)
    assert no_project.value.status == 422 and no_project.value.field == "project"
    with pytest.raises(tb.BehaviorError) as no_integration:
        tb._validate(tb.TicketBehaviorFields(project="ITS"), is_default=False)
    assert no_integration.value.status == 422 and no_integration.value.field == "integration"
    tb._validate(tb.TicketBehaviorFields(integration=JIRA, repository_mode="finding"), is_default=False)


def test_slugs_are_unique_and_never_default() -> None:
    assert tb._slug_for("Network team", set()) == "network-team"
    assert tb._slug_for("Network team", {"network-team"}) == "network-team-2"
    assert tb._slug_for("Default", set()) == "default-2"
    assert tb._slug_for("!!!", set()) == "team"


# --- the migration's mapping (pure) ---------------------------------------------


def test_a_single_target_platform_keeps_its_ticket_behaviour_in_the_default() -> None:
    """ctem.one's shape: the organization's Jira ITS target and its behaviour become the Default as they are."""
    m = _migration()
    sync = {"record_type": "Bug", "labels": ["ctem"], "priority_map": {"P1": "Highest"}, "require_steps": True}
    default, teams, counts = m.behaviors_of({"integration": JIRA, "project": "ITS", "sync": sync}, set())
    assert default == {
        "integration": JIRA,
        "project": "ITS",
        "repository_mode": "fixed",
        "repository": "",
        "sync": sync,
    }
    assert teams == [] and counts == {"rules": 0, "untargeted": 0, "dropped_teams": 0, "duplicate_teams": 0}
    assert TicketingSync.model_validate(default["sync"]).require_steps is True


def test_named_targets_become_the_default_and_one_behaviour_per_team() -> None:
    m = _migration()
    ticketing = {
        "targets": [
            {"id": "main", "integration": JIRA, "project": "SEC"},
            {"id": "net", "name": "Network", "integration": SNOW, "project": "NET", "owner_group": TEAM_A},
            {"id": "net2", "integration": SNOW, "project": "NET2", "owner_group": TEAM_A},
            {"id": "gone", "integration": SNOW, "project": "X", "owner_group": str(uuid.uuid4())},
            {"id": "loose", "integration": SNOW, "project": "Y"},
        ],
        "rules": [{"target": "loose", "asset_type": "host"}],
        "default_target": "main",
    }
    default, teams, counts = m.behaviors_of(ticketing, {TEAM_A})
    assert default["integration"] == JIRA and default["project"] == "SEC"
    assert [(t["slug"], t["owner_group_id"], t["project"]) for t in teams] == [("net", TEAM_A, "NET")]
    assert counts == {"rules": 1, "untargeted": 1, "dropped_teams": 1, "duplicate_teams": 1}


def test_the_named_default_target_keeps_its_tickets_on_the_default() -> None:
    """davidloiret P2: a named target that becomes the Default hands its tickets over with their correlation."""
    m = _migration()
    ticketing = {
        "targets": [
            {"id": "main", "integration": JIRA, "project": "SEC"},
            {"id": "net", "integration": SNOW, "project": "NET", "owner_group": TEAM_A},
        ],
        "default_target": "main",
    }
    _default, teams, _counts = m.behaviors_of(ticketing, {TEAM_A})
    assert m.default_slug(ticketing, teams) == "main"
    tickets = [
        {"key": "SEC-1", "sync": {"target": "main", "correlation": "xtm-ctem-abc-main", "state": "linked"}},
        {"key": "NET-1", "sync": {"target": "net", "correlation": "xtm-ctem-abc-net"}},
        {"key": "OLD-1"},
    ]
    moved = m.retarget_tickets(tickets, "main")
    assert moved is not None
    assert moved[0] == {"key": "SEC-1", "sync": {"correlation": "xtm-ctem-abc-main", "state": "linked"}}
    assert moved[1:] == tickets[1:]
    assert m.retarget_tickets([tickets[1]], "main") is None
    # The legacy single target, no named target, or a chosen target kept as a team behaviour: nothing moves.
    assert m.default_slug({"integration": JIRA, "project": "ITS", "targets": ticketing["targets"]}, []) == ""
    assert m.default_slug(None, []) == ""
    assert m.default_slug({"targets": [{"id": "net", "owner_group": TEAM_A}]}, [{"slug": "net"}]) == ""
    assert m.default_slug({"targets": [{"id": "first"}, {"id": "second"}]}, []) == "first"


class _NoGroups:
    async def get(self, _model, _key):
        return None


async def test_an_unknown_team_is_refused_before_the_flush() -> None:
    """davidloiret P3: a team id that is not a platform group answers 422 unknown_team, never team_taken."""
    with pytest.raises(tb.BehaviorError) as refused:
        await tb._require_team(_NoGroups(), uuid.uuid4())  # type: ignore[arg-type]
    assert refused.value.status == 422 and refused.value.code == "unknown_team"
    assert refused.value.field == "owner_group_id"


def test_an_organization_with_no_ticketing_gets_an_empty_default() -> None:
    m = _migration()
    default, teams, _counts = m.behaviors_of(None, set())
    assert default["integration"] == "" and default["project"] == "" and teams == []


def test_the_downgrade_writes_the_default_back_as_the_single_target() -> None:
    m = _migration()
    back = m.ticketing_of(
        {"integration": JIRA, "project": "ITS", "sync": {"record_type": "Bug"}},
        [{"slug": "net", "name": "Network", "integration": SNOW, "project": "NET", "owner_group_id": TEAM_A}],
    )
    assert back["integration"] == JIRA and back["project"] == "ITS" and back["sync"] == {"record_type": "Bug"}
    assert back["targets"][0]["id"] == "net" and back["targets"][0]["owner_group"] == TEAM_A
    assert back["rules"] == [] and back["default_target"] == ""
