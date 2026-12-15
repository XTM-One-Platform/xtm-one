"""The share-grant write rule of an agent: the owner or an admin only (#4681).

Unit tests of the helpers the REST update and the ``update_agent`` tool share:
a ``config`` grantee's change of any grant or tier is refused, an unchanged
form (another order, another id spelling) is not a change.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.api.v1.helpers import (SHARE_GRANTS_OWNER_ONLY,
                                can_change_share_grants,
                                share_grants_change_refusal,
                                share_grants_snapshot)

OWNER = uuid.uuid4()
GRANTEE = uuid.uuid4()
OTHER = uuid.uuid4()
GROUP = uuid.uuid4()


def _agent(**over: object) -> SimpleNamespace:
    fields: dict[str, object] = {
        "user_id": OWNER,
        "shared_user_ids": [str(GRANTEE), str(OTHER)],
        "shared_user_permissions": {str(GRANTEE): "config", str(OTHER): "read_only"},
        "shared_group_ids": [str(GROUP)],
        "shared_group_permissions": {str(GROUP): "config"},
    }
    fields.update(over)
    return SimpleNamespace(**fields)


def test_only_the_owner_or_an_admin_may_change_grants() -> None:
    agent = _agent()
    assert can_change_share_grants(OWNER, False, agent)
    assert can_change_share_grants(str(OWNER).upper(), False, agent)
    assert can_change_share_grants(GRANTEE, True, agent)
    assert not can_change_share_grants(GRANTEE, False, agent)
    assert not can_change_share_grants(None, False, agent)
    assert not can_change_share_grants(GRANTEE, False, _agent(user_id=None))


def test_a_grantee_raising_its_own_tier_is_refused() -> None:
    agent = _agent()
    before = share_grants_snapshot(agent)
    agent.shared_user_permissions = {str(GRANTEE): "config_with_chats", str(OTHER): "read_only"}
    assert share_grants_change_refusal(GRANTEE, False, agent, before) == SHARE_GRANTS_OWNER_ONLY


def test_a_group_tier_change_a_new_grant_and_a_removal_are_refused() -> None:
    for change in (
        {"shared_group_permissions": {str(GROUP): "config_with_chats"}},
        {"shared_user_ids": [str(GRANTEE), str(OTHER), str(uuid.uuid4())]},
        {"shared_user_ids": [str(GRANTEE)]},
        {"shared_group_ids": None, "shared_group_permissions": None},
    ):
        agent = _agent()
        before = share_grants_snapshot(agent)
        for key, value in change.items():
            setattr(agent, key, value)
        assert share_grants_change_refusal(GRANTEE, False, agent, before) == SHARE_GRANTS_OWNER_ONLY
        assert share_grants_change_refusal(OWNER, False, agent, before) is None
        assert share_grants_change_refusal(GRANTEE, True, agent, before) is None


def test_an_unchanged_form_is_not_a_change() -> None:
    agent = _agent()
    before = share_grants_snapshot(agent)
    agent.shared_user_ids = [str(OTHER), str(GRANTEE).replace("-", "")]
    agent.shared_user_permissions = {str(OTHER): "read_only", str(GRANTEE): "config"}
    assert share_grants_change_refusal(GRANTEE, False, agent, before) is None
