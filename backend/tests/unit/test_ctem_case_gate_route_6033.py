# SPDX-License-Identifier: Apache-2.0

"""A case gate an agent files follows the case's decision routing, not an explicit person (#6033)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item as work_item_service
from app.services.ctem.cases import decision_route
from app.services.ctem.decisions import decision_routing as routing
from app.services.ctem.repairs import case_gate_route_repair as repair

CASE = uuid.UUID("00000000-0000-4000-8000-0000000000c1")
MEMBER = uuid.UUID("00000000-0000-4000-8000-000000000011")
OWNER = uuid.UUID("00000000-0000-4000-8000-000000000012")
TEAM = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

TEAM_ROUTE = decision_route.DecisionRoute(group_ids=(str(TEAM),), via=decision_route.VIA_GROUP_OWNER)
OWNER_ROUTE = decision_route.DecisionRoute(user_id=OWNER, via=decision_route.VIA_OWNER)


@pytest.mark.parametrize(
    "prefix",
    [
        "ctem:production-change:",
        "ctem:accept-risk:",
        "ctem:close-without-retest:",
        "ctem:review:",
        "ctem:validation:",
        "ctem:scoping-not-relevant:",
        "ctem:remediation:",
        "ctem:f2:mobilize:",
    ],
)
def test_every_case_gate_prefix_names_its_case(prefix: str) -> None:
    assert routing.gate_case_id(f"{prefix}{CASE}") == CASE


def test_the_shared_gate_prefixes_are_all_routed() -> None:
    from app.agents.builtin_agents import CTEM_F1_GATE_PREFIXES, CTEM_F2_GATE_PREFIXES

    assert set(CTEM_F1_GATE_PREFIXES) | set(CTEM_F2_GATE_PREFIXES) <= set(decision_route.CASE_GATE_PREFIXES)


@pytest.mark.parametrize("key", [None, "", "dev:xtm-one-6033", "ctem:production-change:not-a-case", "ctem:f1:state"])
def test_a_key_without_a_case_routes_nothing(key: str | None) -> None:
    assert routing.gate_case_id(key) is None


def test_the_routed_note_keeps_the_named_person_as_context() -> None:
    line = routing.routed_note(TEAM_ROUTE, "member@example.com")
    assert f"group:{TEAM}" in line
    assert "Named by the agent: member@example.com" in line
    assert "Named by the agent" not in routing.routed_note(TEAM_ROUTE)


def _route_to(route: decision_route.DecisionRoute | None) -> Any:
    async def _gate_route(_db: object, _key: object) -> decision_route.DecisionRoute | None:
        return route

    return _gate_route


async def test_a_team_owned_case_gate_waits_for_the_team(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "gate_route", _route_to(TEAM_ROUTE))
    routed = await work_item_service._case_gate_route(
        object(), f"ctem:production-change:{CASE}", True, "member@example.com", resolved=(MEMBER, None)
    )
    assert routed is not None
    user_id, groups, line = routed
    assert user_id is None
    assert groups == [str(TEAM)]
    assert line is not None and "Named by the agent: member@example.com" in line


async def test_a_person_owned_case_gate_waits_for_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "gate_route", _route_to(OWNER_ROUTE))
    routed = await work_item_service._case_gate_route(
        object(), f"ctem:accept-risk:{CASE}", True, "member@example.com", resolved=(MEMBER, None)
    )
    assert routed == (OWNER, None, routing.routed_note(OWNER_ROUTE, "member@example.com"))


async def test_naming_the_route_itself_adds_no_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "gate_route", _route_to(OWNER_ROUTE))
    routed = await work_item_service._case_gate_route(
        object(), f"ctem:accept-risk:{CASE}", True, str(OWNER), resolved=(OWNER, None)
    )
    assert routed == (OWNER, None, None)


async def test_no_recipient_named_takes_the_route_silently(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "gate_route", _route_to(TEAM_ROUTE))
    routed = await work_item_service._case_gate_route(object(), f"ctem:review:{CASE}", True, None)
    assert routed == (None, [str(TEAM)], None)


async def test_a_non_case_key_keeps_todays_recipient(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[object] = []

    async def _never(_db: object, key: object) -> None:
        called.append(key)

    monkeypatch.setattr(routing, "gate_route", _never)
    assert await work_item_service._case_gate_route(object(), "dev:xtm-one-6033", True, "x@example.com") is None
    assert await work_item_service._case_gate_route(object(), f"ctem:review:{CASE}", False, "x@example.com") is None
    assert called == []


async def test_an_empty_route_keeps_todays_recipient(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routing, "gate_route", _route_to(None))
    assert await work_item_service._case_gate_route(object(), f"ctem:review:{CASE}", True, "x@example.com") is None


class _Savepoint:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Result:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[object]:
        return self._rows

    def __iter__(self) -> Any:
        return iter(self._rows)


class _Session:
    """Answers *results* to its reads, in order; savepoints and flushes are no-ops."""

    def __init__(self, *results: list[object]) -> None:
        self.results = list(results)
        self.queries: list[object] = []
        self.flushed = 0

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()

    async def execute(self, query: object) -> _Result:
        self.queries.append(query)
        return _Result(self.results.pop(0) if self.results else [])

    async def flush(self) -> None:
        self.flushed += 1


def _card(key: str, *, user: uuid.UUID | None = MEMBER, groups: list[str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=key,
        waits_for_user_id=user,
        waits_for_group_ids=groups,
        payload={},
        description="brief",
        last_activity_at=None,
    )


async def test_an_owner_change_moves_an_open_accept_risk_card(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.dialects import postgresql

    from app.services import work_item_group_reroute

    card = _card(f"ctem:accept-risk:{CASE}")

    async def _team(_db: object, _case: object) -> decision_route.DecisionRoute:
        return TEAM_ROUTE

    async def _sync(_db: object, _item: object, _to: str) -> None:
        return None

    monkeypatch.setattr(decision_route, "route_decision", _team)
    monkeypatch.setattr(work_item_group_reroute, "sync_open_decision", _sync)
    session = _Session([card])
    case = SimpleNamespace(id=CASE, owner_user_id=None, owner_group_id=TEAM, organization_id=None)
    assert await decision_route.move_pending_cards(session, case, now=NOW) == 1
    assert card.waits_for_group_ids == [str(TEAM)] and card.waits_for_user_id is None
    sql = str(session.queries[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert f"ctem:accept-risk:{CASE}" in sql and f"ctem:production-change:{CASE}" in sql


async def test_damping_still_holds_on_a_gate_that_just_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    card = _card(f"ctem:accept-risk:{CASE}")
    card.payload = {decision_route.MOVED_AT_KEY: (NOW - timedelta(minutes=5)).isoformat()}

    async def _team(_db: object, _case: object) -> decision_route.DecisionRoute:
        return TEAM_ROUTE

    monkeypatch.setattr(decision_route, "route_decision", _team)
    case = SimpleNamespace(id=CASE, owner_user_id=None, owner_group_id=TEAM, organization_id=None)
    assert await decision_route.move_pending_cards(_Session([card]), case, now=NOW) == 0
    assert card.waits_for_user_id == MEMBER


async def test_the_boot_repair_moves_a_single_person_card_of_a_team_case(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item_group_reroute

    single = _card(f"ctem:production-change:{CASE}")
    grouped = _card(f"ctem:review:{CASE}", user=None, groups=[str(TEAM)])
    synced: list[tuple[uuid.UUID, str]] = []

    async def _team(_db: object, _case: object) -> decision_route.DecisionRoute:
        return TEAM_ROUTE

    async def _sync(_db: object, item: SimpleNamespace, to: str) -> None:
        synced.append((item.id, to))

    monkeypatch.setattr(decision_route, "route_decision", _team)
    monkeypatch.setattr(work_item_group_reroute, "sync_open_decision", _sync)
    case = SimpleNamespace(id=CASE, owner_user_id=None, owner_group_id=TEAM, organization_id=None)
    session = _Session([single, grouped], [case])
    assert await repair.reroute_single_person_gates(session, now=NOW) == 1
    assert single.waits_for_user_id is None and single.waits_for_group_ids == [str(TEAM)]
    assert single.payload[decision_route.MOVED_AT_KEY] == NOW.isoformat()
    assert str(MEMBER) in single.description.splitlines()[0]
    assert synced == [(single.id, "groups")]
    # the card already on the team is left as it is
    assert grouped.description == "brief"


async def test_the_boot_repair_reads_only_open_unanswered_cards() -> None:
    from sqlalchemy.dialects import postgresql

    session = _Session([])
    assert await repair.reroute_single_person_gates(session, now=NOW) == 0
    sql = str(session.queries[0].compile(dialect=postgresql.dialect()))
    # an answered card has needs_human cleared, a finished one a terminal status: neither is read
    assert "needs_human IS true" in sql
    assert "status NOT IN" in sql
    assert "waits_for_user_id IS NOT NULL" in sql


async def test_the_boot_repair_leaves_a_person_route(monkeypatch: pytest.MonkeyPatch) -> None:
    single = _card(f"ctem:production-change:{CASE}")

    async def _owner(_db: object, _case: object) -> decision_route.DecisionRoute:
        return OWNER_ROUTE

    monkeypatch.setattr(decision_route, "route_decision", _owner)
    case = SimpleNamespace(id=CASE, owner_user_id=OWNER, owner_group_id=None, organization_id=None)
    assert await repair.reroute_single_person_gates(_Session([single], [case]), now=NOW) == 0
    assert single.waits_for_user_id == MEMBER


def test_the_repair_runs_with_the_upgrade_repairs() -> None:
    from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs

    assert "ctem-case-gate-route-repair" in [name for name, _ in ctem_upgrade_repairs._repairs()]
