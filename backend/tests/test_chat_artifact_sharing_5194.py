"""Sharing a chat artifact apart from its conversation (xtm-one #5194, slice 8).

``file_access.shared_artifact_permission`` is the grant: the tier a
``chat_artifact_shares`` row gives a person, directly, through a group, or
through the company tier (read only, unless narrowed); only a text artifact
of a conversation, never an internal file, never another file of the same
conversation. ``chat_artifacts.may_share_artifact`` keeps the grant write to
the conversation's owner and an admin.
"""

from __future__ import annotations

import types
import uuid

import pytest

from app.api.v1 import chat_artifacts
from app.models.chat_artifact_share import ChatArtifactShare
from app.services import file_access

OWNER = uuid.uuid4()
CONV = uuid.uuid4()


def _user(uid: uuid.UUID | None = None, role: str = "user") -> types.SimpleNamespace:
    return types.SimpleNamespace(id=uid or uuid.uuid4(), role=role)


def _file(filename: str = "rule.sigma", source: str | None = "generated") -> types.SimpleNamespace:
    return types.SimpleNamespace(id=uuid.uuid4(), user_id=OWNER, conversation_id=CONV, filename=filename, source=source)


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _Db:
    """Answers the share lookup with *share* when it names the file's artifact, else the conversation's owner."""

    def __init__(self, share=None, conv_owner=OWNER):
        self.share = share
        self.conv_owner = conv_owner
        self.share_reads = 0

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0].get("entity")
        if entity is ChatArtifactShare:
            self.share_reads += 1
            return _Result(self.share)
        return _Result(self.conv_owner)


def _share(**grants) -> ChatArtifactShare:
    return ChatArtifactShare(
        id=uuid.uuid4(),
        user_id=OWNER,
        conversation_id=CONV,
        filename="rule.sigma",
        is_company_managed=grants.pop("is_company_managed", False),
        access_restricted=grants.pop("access_restricted", False),
        **grants,
    )


async def _tier(share, user, groups=(), file_att=None):
    return await file_access.shared_artifact_permission(_Db(share), file_att or _file(), user, list(groups))


async def test_no_share_grants_nothing():
    assert await _tier(None, _user()) is None


async def test_a_person_gets_the_tier_their_grant_names():
    reader, editor = uuid.uuid4(), uuid.uuid4()
    share = _share(
        shared_user_ids=[str(reader), str(editor)],
        shared_user_permissions={str(reader): "read_only", str(editor): "config"},
    )
    assert await _tier(share, _user(reader)) == "read_only"
    assert await _tier(share, _user(editor)) == "config"
    assert await _tier(share, _user()) is None


async def test_a_group_grant_reaches_its_members():
    group = str(uuid.uuid4())
    share = _share(shared_group_ids=[group], shared_group_permissions={group: "config"})
    assert await _tier(share, _user(), groups=[group]) == "config"
    assert await _tier(share, _user(), groups=[str(uuid.uuid4())]) is None


async def test_the_company_tier_reads_only_unless_narrowed():
    assert await _tier(_share(is_company_managed=True), _user()) == "read_only"
    assert await _tier(_share(is_company_managed=True, access_restricted=True), _user()) is None


@pytest.mark.parametrize("filename", ["report.pdf", "chart.png"])
async def test_a_file_that_is_not_a_text_artifact_is_never_reached(filename):
    share = _share(is_company_managed=True)
    db = _Db(share)
    assert await file_access.shared_artifact_permission(db, _file(filename), _user(), []) is None
    assert db.share_reads == 0


async def test_an_internal_file_is_never_reached():
    from app.llm.base import CHECKPOINT_FILE_SOURCE

    db = _Db(_share(is_company_managed=True))
    assert await file_access.shared_artifact_permission(db, _file(source=CHECKPOINT_FILE_SOURCE), _user(), []) is None


async def test_only_the_conversation_owner_or_an_admin_shares():
    file_att = _file()
    assert await chat_artifacts.may_share_artifact(_Db(conv_owner=OWNER), file_att, _user(OWNER))
    assert await chat_artifacts.may_share_artifact(_Db(conv_owner=OWNER), file_att, _user(role="admin"))
    assert not await chat_artifacts.may_share_artifact(_Db(conv_owner=OWNER), file_att, _user())


def test_the_share_is_a_visibility_entity():
    from typing import get_args

    from app.api.v1.helpers import CompanyManagedEntity
    from app.services.presentation_sharing import SharedEntity

    assert ChatArtifactShare in get_args(CompanyManagedEntity.__value__)
    assert ChatArtifactShare in get_args(SharedEntity.__value__)
