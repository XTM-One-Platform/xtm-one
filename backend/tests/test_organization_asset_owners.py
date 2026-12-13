# SPDX-License-Identifier: Apache-2.0

"""The owner of an asset: set on the asset, inherited from its smallest owned group, else the default (#5150)."""

import uuid
from typing import Any

from app.services.inventory.asset_owners import (
    FROM_ASSET,
    FROM_DEFAULT,
    FROM_GROUP,
    GroupOwner,
    OwnerRef,
    labelled,
    live_refs,
    match_text,
    pick_owner,
)

ALICE = OwnerRef(user_id=uuid.uuid4())
INFRA = OwnerRef(group_id=uuid.uuid4())
IT = OwnerRef(group_id=uuid.uuid4())
DEFAULT = OwnerRef(user_id=uuid.uuid4())


def _group(name: str, size: int, owner: OwnerRef | None) -> GroupOwner:
    return GroupOwner(uuid.uuid4(), name, size, owner)


def test_an_asset_inherits_its_group_owner() -> None:
    picked = pick_owner(None, [_group("Servers", 40, INFRA)], DEFAULT)
    assert picked.owner == INFRA and picked.origin == FROM_GROUP
    assert picked.via_group is not None and picked.via_group.name == "Servers"
    assert picked.contributors == ()


def test_the_owner_set_on_the_asset_overrides_its_groups() -> None:
    picked = pick_owner(ALICE, [_group("Servers", 40, INFRA)], DEFAULT)
    assert picked.owner == ALICE and picked.origin == FROM_ASSET and picked.via_group is None
    # The group owner it overrides still works on the case, as a contributor.
    assert picked.contributors == (INFRA,)


def test_the_smallest_owned_group_wins_and_the_others_contribute() -> None:
    groups = [_group("All endpoints", 900, IT), _group("Linux servers", 12, INFRA), _group("Unowned", 3, None)]
    picked = pick_owner(None, groups, DEFAULT)
    assert picked.owner == INFRA and picked.via_group is not None and picked.via_group.name == "Linux servers"
    assert picked.contributors == (IT,)


def test_an_owner_set_on_the_asset_names_what_removing_it_leaves() -> None:
    """#5152 UX r1 B2: the picker offers the inherited owner, else the default, never a bare 'No owner'."""
    group = _group("Servers", 40, INFRA)
    picked = pick_owner(ALICE, [group], DEFAULT)
    assert picked.fallback is not None
    assert picked.fallback.owner == INFRA and picked.fallback.origin == FROM_GROUP
    assert picked.as_dict()["fallback"]["via_group"] == {"id": str(group.group_id), "name": "Servers"}
    to_default = pick_owner(ALICE, [_group("Unowned", 3, None)], DEFAULT).as_dict()["fallback"]
    assert to_default["origin"] == FROM_DEFAULT and to_default["owner"] == DEFAULT.as_dict()
    assert pick_owner(ALICE, [], None).as_dict()["fallback"] is None
    # Only an owner set on the asset carries the key.
    assert "fallback" not in pick_owner(None, [group], DEFAULT).as_dict()


def test_an_unresolved_subject_key_that_is_not_an_id_is_skipped() -> None:
    from app.services.inventory.asset_owners import _uuid

    value = uuid.uuid4()
    assert _uuid(str(value)) == value
    assert _uuid("not-an-id") is None


def test_a_size_tie_is_broken_by_the_group_name() -> None:
    picked = pick_owner(None, [_group("b-team", 5, IT), _group("A-team", 5, INFRA)], None)
    assert picked.owner == INFRA


def test_a_contributor_equal_to_the_owner_is_left_out() -> None:
    picked = pick_owner(None, [_group("Small", 2, INFRA), _group("Large", 20, INFRA), _group("Mid", 9, IT)], None)
    assert picked.owner == INFRA and picked.contributors == (IT,)


def test_no_owned_group_falls_back_to_the_default_then_nobody() -> None:
    assert pick_owner(None, [_group("Unowned", 3, None)], DEFAULT).origin == FROM_DEFAULT
    nobody = pick_owner(None, [], None)
    assert nobody.owner is None and nobody.origin is None
    assert nobody.as_dict() == {"owner": None, "origin": None, "via_group": None, "contributors": []}


def test_an_owner_text_matches_a_user_by_email_then_a_group_by_name() -> None:
    users = {"jane@example.com": ALICE.user_id}
    groups = {"infra team": INFRA.group_id}
    assert match_text(" Jane@Example.com ", users, groups) == ALICE
    assert match_text("Infra   Team", users, groups) == INFRA
    # A name that is neither is never guessed.
    assert match_text("Jane Doe", users, groups) is None
    assert match_text("", users, groups) is None


def test_the_dict_names_the_kind_and_the_group_inherited_from() -> None:
    group = _group("Servers", 4, INFRA)
    out = pick_owner(None, [group], None).as_dict()
    assert out["owner"] == {"kind": "group", "id": str(INFRA.group_id)}
    assert out["via_group"] == {"id": str(group.group_id), "name": "Servers"}


def test_an_owner_that_no_longer_resolves_reads_as_unset() -> None:
    gone_user = OwnerRef(user_id=uuid.uuid4())
    gone_group = OwnerRef(group_id=uuid.uuid4())
    refs = {
        ("asset", "a"): ALICE,
        ("asset", "b"): gone_user,
        ("asset_group", "g1"): INFRA,
        ("asset_group", "g2"): gone_group,
        ("asset", "c"): None,
    }
    assert ALICE.user_id is not None and INFRA.group_id is not None
    live = live_refs(refs, active_users=[ALICE.user_id], groups=[INFRA.group_id])
    assert live == {
        ("asset", "a"): ALICE,
        ("asset", "b"): None,
        ("asset_group", "g1"): INFRA,
        ("asset_group", "g2"): None,
        ("asset", "c"): None,
    }
    # The asset whose own owner is gone falls through to its owned group.
    picked = pick_owner(live[("asset", "b")], [_group("Servers", 4, live[("asset_group", "g1")])], DEFAULT)
    assert picked.owner == INFRA and picked.origin == FROM_GROUP


def test_an_owner_is_answered_with_its_name_for_every_reader() -> None:
    """#5152: the inventory reader sees the owner's name without the directory or the groups list."""
    labels: dict[tuple[str, str], dict[str, Any]] = {
        ("user", str(ALICE.user_id)): {"name": "Alice Martin", "email": "alice@example.com"},
        ("group", str(INFRA.group_id)): {"name": "Infra", "members": 4},
    }
    assert labelled(ALICE.as_dict(), labels) == {
        "kind": "user",
        "id": str(ALICE.user_id),
        "name": "Alice Martin",
        "email": "alice@example.com",
    }
    assert labelled(INFRA.as_dict(), labels) == {
        "kind": "group",
        "id": str(INFRA.group_id),
        "name": "Infra",
        "members": 4,
    }
    # A ref with no label (deleted since) keeps its kind and id; no owner stays none.
    assert labelled(IT.as_dict(), labels) == IT.as_dict()
    assert labelled(None, labels) is None


def test_an_administrator_sets_an_asset_owner_by_the_asset_id() -> None:
    """#5152: the inventory addresses an asset by its id; the write route is admin-only and keyed on it."""
    from fastapi.routing import APIRoute

    from app.api.v1 import organization_profile as api

    route = next(
        r
        for r in api.router.routes
        if isinstance(r, APIRoute) and r.path.endswith("/assets/{asset_id}/owner") and "PUT" in r.methods
    )
    from app.api.deps import require_admin

    assert require_admin in [d.call for d in route.dependant.dependencies]


def test_every_reader_reads_the_owners_of_a_page_of_asset_groups_in_one_call() -> None:
    """#5310: the Asset groups list reads the owner set on each group in one POST, open to every inventory reader."""
    from fastapi.routing import APIRoute

    from app.api.deps import require_admin
    from app.api.v1 import organization_profile as api

    route = next(
        r
        for r in api.router.routes
        if isinstance(r, APIRoute) and r.path.endswith("/asset-groups/owners") and "POST" in r.methods
    )
    assert require_admin not in [d.call for d in route.dependant.dependencies]


async def test_group_owners_answers_every_group_asked_none_when_unset() -> None:
    """#5310: an empty page reads nothing; the batched read never falls back to a synced text."""
    from app.services.inventory.asset_owners import group_owners

    assert await group_owners(None, uuid.uuid4(), []) == {}  # type: ignore[arg-type]
