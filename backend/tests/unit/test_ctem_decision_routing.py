# SPDX-License-Identifier: Apache-2.0

"""The decision routing of a CTEM case (#5151): the fallback chain, group fan-out, pin and damping."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.services import ctem_decision_routing as routing

OWNER = uuid.UUID("00000000-0000-4000-8000-000000000001")
OTHER = uuid.UUID("00000000-0000-4000-8000-000000000002")
THIRD = uuid.UUID("00000000-0000-4000-8000-000000000003")
GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000aa")
FALLBACK_GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000bb")
OPERATORS = ("00000000-0000-4000-8000-0000000000cc",)


def _route(**kwargs: object) -> routing.DecisionRoute:
    base: dict[str, object] = {
        "owner_user_id": OWNER,
        "owner_group_id": None,
        "owner_decides": True,
        "owning_group_deciders": [],
        "fallback": routing.Fallback(),
        "fallback_decides": False,
        "operators": OPERATORS,
    }
    base.update(kwargs)
    return routing.pick_route(**base)  # type: ignore[arg-type]


def test_owner_who_decides_gets_the_card() -> None:
    route = _route()
    assert route.via == routing.VIA_OWNER
    assert route.recipient == str(OWNER)
    assert not route.owner_cannot_decide


def test_group_owner_fans_out_to_every_member() -> None:
    route = _route(owner_group_id=GROUP, owning_group_deciders=[OWNER])
    assert route.via == routing.VIA_GROUP_OWNER
    assert route.recipient == f"group:{GROUP}"
    assert not route.owner_cannot_decide


def test_owner_without_decide_goes_to_the_only_decider_of_the_owning_group() -> None:
    route = _route(owner_group_id=GROUP, owner_decides=False, owning_group_deciders=[OTHER])
    assert route.via == routing.VIA_OWNING_GROUP_DECIDERS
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
        fallback=routing.Fallback(user_id=THIRD),
        fallback_decides=True,
    )
    assert route.via == routing.VIA_FALLBACK
    assert route.recipient == str(THIRD)
    assert route.owner_cannot_decide


def test_decision_fallback_group() -> None:
    route = _route(owner_decides=False, fallback=routing.Fallback(group_id=FALLBACK_GROUP), fallback_decides=True)
    assert route.recipient == f"group:{FALLBACK_GROUP}"


def test_fallback_that_lost_decide_is_skipped_for_the_operators() -> None:
    route = _route(owner_decides=False, fallback=routing.Fallback(user_id=THIRD), fallback_decides=False)
    assert route.via == routing.VIA_OPERATORS
    assert route.recipient == f"group:{OPERATORS[0]}"
    assert route.owner_cannot_decide


def test_nobody_answers_an_empty_route() -> None:
    route = _route(owner_user_id=None, owner_decides=False, operators=())
    assert route.via == routing.VIA_NONE
    assert route.recipient is None


def test_parse_fallback() -> None:
    assert routing.parse_fallback(f"user:{OWNER}") == routing.Fallback(user_id=OWNER)
    assert routing.parse_fallback(f"group:{GROUP}") == routing.Fallback(group_id=GROUP)
    assert routing.parse_fallback("someone@example.com").empty
    assert routing.parse_fallback("").empty
    assert routing.parse_fallback("user:not-a-uuid").empty


@dataclass
class _Event:
    kind: str
    actor: str


def test_admin_pin_is_read_from_a_person_owner_event() -> None:
    assert routing.owner_pinned([_Event("owner", str(OWNER))])
    assert not routing.owner_pinned([_Event("owner", "system"), _Event("note", str(OWNER))])


def test_damping_keeps_a_card_that_just_moved() -> None:
    now = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    assert routing.may_move(None, now)
    assert not routing.may_move(now - timedelta(minutes=5), now)
    assert routing.may_move(now - routing.DAMPING, now)


@dataclass
class _Answer:
    by: str
    at: datetime | None


def test_card_target_of_a_group_and_a_person() -> None:
    assert routing.card_target(routing.DecisionRoute(group_ids=(str(GROUP),), via=routing.VIA_GROUP_OWNER)) == (
        None,
        [str(GROUP)],
    )
    assert routing.card_target(routing.DecisionRoute(user_id=OWNER, via=routing.VIA_OWNER)) == (OWNER, None)


def test_moved_at_reads_the_card_payload() -> None:
    now = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)
    assert routing._moved_at({routing.MOVED_AT_KEY: now.isoformat()}) == now
    assert routing._moved_at({}) is None
    assert routing._moved_at({routing.MOVED_AT_KEY: "garbage"}) is None
    assert routing._moved_at(None) is None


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
    assert await routing.move_pending_cards(_BrokenSession(), case, now=now) == 0
