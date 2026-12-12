# SPDX-License-Identifier: Apache-2.0

"""The owner of an asset: set on the asset, inherited from its smallest owned group, else the default (#5150)."""

import uuid

from app.services.organization_asset_owners import (
    FROM_ASSET,
    FROM_DEFAULT,
    FROM_GROUP,
    GroupOwner,
    OwnerRef,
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
