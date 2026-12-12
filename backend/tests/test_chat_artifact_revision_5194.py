"""A person's edit of a chat artifact saved as its next version (xtm-one #5194, slice 7).

``POST /api/v1/chat/files/{id}/revisions``: the permission matrix (the file's
owner, the conversation's owner and an admin save; a shared reader and an
organisation-link reader read only; an outsider gets the unknown-file 404),
the formats, the cap, and the revision written as the person's own file of the
same name in the same conversation.
"""

from __future__ import annotations

import types
import uuid

import pytest
from fastapi import HTTPException

from app.api.v1 import chat_artifacts
from app.tools.artifact_stream import ARTIFACT_MAX_CHARS

OWNER = uuid.uuid4()
CONV = uuid.uuid4()


def _user(uid: uuid.UUID | None = None, role: str = "user") -> types.SimpleNamespace:
    return types.SimpleNamespace(id=uid or uuid.uuid4(), role=role)


def _file(filename: str = "rule.sigma", owner: uuid.UUID | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        user_id=owner,
        conversation_id=CONV,
        assignment_run_id=None,
        filename=filename,
        content_type="text/plain",
        deleted_at=None,
    )


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _Db:
    """The conversation's owner is the only row the route reads."""

    def __init__(self, conv_owner: uuid.UUID | None):
        self.conv_owner = conv_owner

    async def execute(self, _stmt):
        return _Result(self.conv_owner)


@pytest.fixture
def wired(monkeypatch):
    state: dict[str, object] = {"file": _file(), "readable": True}
    stored: list[dict] = []

    async def load_readable_file(db, file_id, user):
        if not state["readable"]:
            raise HTTPException(status_code=404, detail="File not found")
        return state["file"]

    async def persist(**kwargs):
        stored.append(kwargs)
        return types.SimpleNamespace(
            id=uuid.uuid4(),
            filename=kwargs["filename"],
            content_type=kwargs["content_type"],
            size=len(kwargs["raw_bytes"]),
        )

    import app.services.builtin_tools._shared as shared
    import app.services.file_access as file_access
    import app.services.file_retention as file_retention

    monkeypatch.setattr(file_access, "load_readable_file", load_readable_file)
    monkeypatch.setattr(file_retention, "raise_if_deleted", lambda row: None)
    monkeypatch.setattr(shared, "_persist_generated_file", persist)

    async def no_share(*_args, **_kwargs):
        return state.get("share_tier")

    # The artifact's share (slice 8) is read apart: none unless a test grants one.
    monkeypatch.setattr(file_access, "shared_artifact_permission", no_share)
    return state, stored


async def _save(user, db, content="title: edited"):
    return await chat_artifacts.save_artifact_revision(
        str(uuid.uuid4()), chat_artifacts.ArtifactRevisionRequest(content=content), user=user, db=db
    )


async def test_the_conversation_owner_saves_a_version_as_their_own_file(wired):
    state, stored = wired
    state["file"] = _file(owner=None)
    person = _user(OWNER)
    res = await _save(person, _Db(OWNER))
    assert res.filename == "rule.sigma"
    assert res.previous_file_id == str(state["file"].id)
    assert res.download_url == f"/api/v1/chat/files/{res.id}/download"
    [write] = stored
    assert write["user_id"] == str(OWNER)
    assert write["conversation_id"] == str(CONV)
    assert write["source"] == "chat"
    assert write["raw_bytes"] == b"title: edited"


async def test_the_file_owner_and_an_admin_save(wired):
    state, stored = wired
    author = uuid.uuid4()
    state["file"] = _file(owner=author)
    await _save(_user(author), _Db(OWNER))
    await _save(_user(role="admin"), _Db(OWNER))
    assert len(stored) == 2


async def test_a_shared_reader_reads_only(wired):
    _state, stored = wired
    with pytest.raises(HTTPException) as err:
        await _save(_user(), _Db(OWNER))
    assert err.value.status_code == 403
    assert stored == []


async def test_an_artifact_share_at_the_edit_tier_saves_and_the_view_tier_reads_only(wired):
    state, stored = wired
    state["share_tier"] = "config"
    await _save(_user(), _Db(OWNER))
    assert len(stored) == 1
    state["share_tier"] = "read_only"
    with pytest.raises(HTTPException) as err:
        await _save(_user(), _Db(OWNER))
    assert err.value.status_code == 403
    assert len(stored) == 1


async def test_an_outsider_gets_the_unknown_file(wired):
    state, stored = wired
    state["readable"] = False
    with pytest.raises(HTTPException) as err:
        await _save(_user(), _Db(OWNER))
    assert err.value.status_code == 404
    assert stored == []


async def test_a_binary_or_rendered_file_is_not_an_artifact(wired):
    state, stored = wired
    state["file"] = _file("report.pdf", owner=OWNER)
    with pytest.raises(HTTPException) as err:
        await _save(_user(OWNER), _Db(OWNER))
    assert err.value.status_code == 422
    assert stored == []


async def test_a_text_past_the_cap_is_refused(wired):
    _state, stored = wired
    with pytest.raises(HTTPException) as err:
        await _save(_user(OWNER), _Db(OWNER), content="x" * (ARTIFACT_MAX_CHARS + 1))
    assert err.value.status_code == 413
    assert stored == []
