# SPDX-License-Identifier: Apache-2.0

"""The decision routing of a CTEM case (#5151): the fallback chain, group fan-out, pin and damping."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.ctem.cases import decision_route
from app.services.ctem.decisions import decision_routing as routing

OWNER = uuid.UUID("00000000-0000-4000-8000-000000000001")
OTHER = uuid.UUID("00000000-0000-4000-8000-000000000002")
THIRD = uuid.UUID("00000000-0000-4000-8000-000000000003")
GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
FALLBACK_GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000bb")
OPERATORS = ("00000000-0000-4000-8000-0000000000cc",)


def _route(**kwargs: object) -> decision_route.DecisionRoute:
    base: dict[str, object] = {
        "owner_user_id": OWNER,
        "owner_group_id": None,
        "owner_decides": True,
        "owning_group_deciders": [],
        "fallback": decision_route.Fallback(),
        "fallback_decides": False,
        "operators": OPERATORS,
    }
    base.update(kwargs)
    return decision_route.pick_route(**base)  # type: ignore[arg-type]


def test_owner_who_decides_gets_the_card() -> None:
    route = _route()
    assert route.via == decision_route.VIA_OWNER
    assert route.recipient == str(OWNER)
    assert not route.owner_cannot_decide


def test_group_owner_fans_out_to_every_member() -> None:
    route = _route(owner_group_id=GROUP, owning_group_deciders=[OWNER])
    assert route.via == decision_route.VIA_GROUP_OWNER
    assert route.recipient == f"group:{GROUP}"
    assert not route.owner_cannot_decide


def test_owner_without_decide_goes_to_the_only_decider_of_the_owning_group() -> None:
    route = _route(owner_group_id=GROUP, owner_decides=False, owning_group_deciders=[OTHER])
    assert route.via == decision_route.VIA_OWNING_GROUP_DECIDERS
    assert route.recipient == str(OTHER)
    assert route.owner_cannot_decide


def test_owner_without_decide_and_several_deciders_goes_to_the_group() -> None:
    route = _route(owner_group_id=GROUP, owner_decides=False, owning_group_deciders=[OTHER, THIRD])
    assert route.recipient == f"group:{GROUP}"
    assert route.owner_cannot_decide


def test_no_decider_in_the_group_falls_to_the_decision_fallback_user() -> None:
    route = _route(
        owner_group_id=GROUP,
        owner_decides=False,
        fallback=decision_route.Fallback(user_id=THIRD),
        fallback_decides=True,
    )
    assert route.via == decision_route.VIA_FALLBACK
    assert route.recipient == str(THIRD)
    assert route.owner_cannot_decide


def test_decision_fallback_group() -> None:
    route = _route(
        owner_decides=False, fallback=decision_route.Fallback(group_id=FALLBACK_GROUP), fallback_decides=True
    )
    assert route.recipient == f"group:{FALLBACK_GROUP}"


def test_fallback_that_lost_decide_is_skipped_for_the_operators() -> None:
    route = _route(owner_decides=False, fallback=decision_route.Fallback(user_id=THIRD), fallback_decides=False)
    assert route.via == decision_route.VIA_OPERATORS
    assert route.recipient == f"group:{OPERATORS[0]}"
    assert route.owner_cannot_decide


def test_nobody_answers_an_empty_route() -> None:
    route = _route(owner_user_id=None, owner_decides=False, operators=())
    assert route.via == decision_route.VIA_NONE
    assert route.recipient is None


def test_parse_fallback() -> None:
    assert decision_route.parse_fallback(f"user:{OWNER}") == decision_route.Fallback(user_id=OWNER)
    assert decision_route.parse_fallback(f"group:{GROUP}") == decision_route.Fallback(group_id=GROUP)
    assert decision_route.parse_fallback("someone@example.com").empty
    assert decision_route.parse_fallback("").empty
    assert decision_route.parse_fallback("user:not-a-uuid").empty


@dataclass
class _Event:
    kind: str
    actor: str


def test_admin_pin_is_read_from_a_person_owner_event() -> None:
    assert routing.owner_pinned([_Event("owner", str(OWNER))])
    assert not routing.owner_pinned([_Event("owner", "system"), _Event("note", str(OWNER))])


def test_damping_keeps_a_card_that_just_moved() -> None:
    now = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    assert decision_route.may_move(None, now)
    assert not decision_route.may_move(now - timedelta(minutes=5), now)
    assert decision_route.may_move(now - decision_route.DAMPING, now)


@dataclass
class _Answer:
    by: str
    at: datetime | None


def test_card_target_of_a_group_and_a_person() -> None:
    assert decision_route.card_target(
        decision_route.DecisionRoute(group_ids=(str(GROUP),), via=decision_route.VIA_GROUP_OWNER)
    ) == (
        None,
        [str(GROUP)],
    )
    assert decision_route.card_target(decision_route.DecisionRoute(user_id=OWNER, via=decision_route.VIA_OWNER)) == (
        OWNER,
        None,
    )


def test_moved_at_reads_the_card_payload() -> None:
    now = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    assert decision_route._moved_at({decision_route.MOVED_AT_KEY: now.isoformat()}) == now
    assert decision_route._moved_at({}) is None
    assert decision_route._moved_at({decision_route.MOVED_AT_KEY: "garbage"}) is None
    assert decision_route._moved_at(None) is None


def test_first_answer_closes_a_group_card() -> None:
    now = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    first = _Answer("a", now)
    later = _Answer("b", now + timedelta(seconds=3))
    assert routing.first_answer_closes([later, first, _Answer("c", None)]) is first
    assert routing.first_answer_closes([]) is None


class _BrokenSession:
    """A session whose reads all fail, like a test double without savepoints or result helpers."""

    async def execute(self, _query: object) -> object:
        raise RuntimeError("no database")


async def test_moving_cards_never_fails_the_owner_change() -> None:
    case = type("Case", (), {"id": OWNER, "owner_user_id": OWNER, "owner_group_id": None, "organization_id": None})()
    now = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    assert await decision_route.move_pending_cards(_BrokenSession(), case, now=now) == 0


class _Rows:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[object]:
        return self._rows


class _Savepoint:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Session:
    """A session holding the open cards of one case; savepoints and flushes are no-ops."""

    def __init__(self, rows: list[object]) -> None:
        self.rows = rows
        self.flushed = 0

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()

    async def execute(self, _query: object) -> _Rows:
        return _Rows(self.rows)

    async def flush(self) -> None:
        self.flushed += 1


def _card(user_id: uuid.UUID | None, groups: list[str] | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        waits_for_user_id=user_id,
        waits_for_group_ids=groups,
        payload={},
        description="brief",
        last_activity_at=None,
    )


async def test_a_moved_card_re_addresses_its_open_decision_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item_group_reroute

    now = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    moved, kept = _card(OTHER, None), _card(OWNER, None)
    synced: list[tuple[uuid.UUID, uuid.UUID | None, str]] = []

    async def _route_to_owner(_db: object, _case: object) -> decision_route.DecisionRoute:
        return _route()

    async def _sync(_db: object, item: SimpleNamespace, to: str) -> None:
        synced.append((item.id, item.waits_for_user_id, to))

    monkeypatch.setattr(decision_route, "route_decision", _route_to_owner)
    monkeypatch.setattr(work_item_group_reroute, "sync_open_decision", _sync)
    case = SimpleNamespace(id=OWNER, owner_user_id=OWNER, owner_group_id=None, organization_id=None)
    session = _Session([moved, kept])
    assert await decision_route.move_pending_cards(session, case, now=now) == 1
    assert moved.waits_for_user_id == OWNER
    assert moved.payload[decision_route.MOVED_AT_KEY] == now.isoformat()
    # the decisions row follows the card, after the work item is flushed; the card already addressed is left alone
    assert synced == [(moved.id, OWNER, "user")]
    assert session.flushed == 1


async def test_a_failed_decision_row_sync_keeps_the_move(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item_group_reroute

    now = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    card = _card(None, [str(GROUP)])

    async def _route_to_owner(_db: object, _case: object) -> decision_route.DecisionRoute:
        return _route()

    async def _broken(_db: object, _item: object, _to: str) -> None:
        raise RuntimeError("no decisions store")

    monkeypatch.setattr(decision_route, "route_decision", _route_to_owner)
    monkeypatch.setattr(work_item_group_reroute, "sync_open_decision", _broken)
    case = SimpleNamespace(id=OWNER, owner_user_id=OWNER, owner_group_id=None, organization_id=None)
    assert await decision_route.move_pending_cards(_Session([card]), case, now=now) == 1
    assert card.waits_for_user_id == OWNER
    assert card.waits_for_group_ids is None
