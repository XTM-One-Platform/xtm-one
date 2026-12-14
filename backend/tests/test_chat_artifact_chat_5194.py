"""The Chat action of a chat artifact (xtm-one #5194, slice 9).

``POST /api/v1/chat/artifacts/chat``: an artifact of the caller's own
conversation opens there; any other artifact the caller may read (a shared
one, a rule drafted on a case) is copied into a new conversation of the
caller's, as the caller's own file of the same name, the original untouched;
an outsider gets the unknown-file 404; formats and the cap are checked.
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


def _user(uid: uuid.UUID | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(id=uid or uuid.uuid4(), role="user")


def _file(filename: str = "rule.sigma") -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        user_id=None,
        conversation_id=CONV,
        assignment_run_id=None,
        filename=filename,
        content_type="text/plain",
        s3_object_name="chat/x/rule.sigma",
        deleted_at=None,
    )


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _Db:
    """Answers the conversation's owner; records the conversation the route creates."""

    def __init__(self, conv_owner: uuid.UUID | None):
        self.conv_owner = conv_owner
        self.added: list[object] = []

    async def execute(self, _stmt):
        return _Result(self.conv_owner)

    def add(self, row):
        row.id = uuid.uuid4()
        self.added.append(row)

    async def commit(self):
        return None


@pytest.fixture
def wired(monkeypatch):
    state: dict[str, object] = {"file": _file(), "readable": True, "bytes": b"title: rule"}
    stored: list[dict] = []

    async def load_readable_file(db, file_id, user):
        if not state["readable"]:
            raise HTTPException(status_code=404, detail="File not found")
        return state["file"]

    async def persist(**kwargs):
        stored.append(kwargs)
        return types.SimpleNamespace(id=uuid.uuid4(), filename=kwargs["filename"])

    async def download(_name):
        return state["bytes"]

    async def no_stand_in(_db):
        return None

    import app.services.builtin_tools._shared as shared
    import app.services.file_access as file_access
    import app.services.file_retention as file_retention
    import app.services.general_assistant_link as ga_link
    from app.services.file_storage import file_storage

    monkeypatch.setattr(file_access, "load_readable_file", load_readable_file)
    monkeypatch.setattr(file_retention, "raise_if_deleted", lambda row: None)
    monkeypatch.setattr(shared, "_persist_generated_file", persist)
    monkeypatch.setattr(file_storage, "download", download)
    monkeypatch.setattr(ga_link, "general_assistant_stand_in", no_stand_in)
    return state, stored


async def _chat(user, db, **body):
    return await chat_artifacts.open_artifact_in_chat(chat_artifacts.ArtifactChatRequest(**body), user=user, db=db)


async def test_an_artifact_of_the_callers_own_conversation_is_focused_there(wired):
    state, stored = wired
    db = _Db(OWNER)
    res = await _chat(_user(OWNER), db, file_id=str(state["file"].id))
    assert res.created is False
    assert res.conversation_id == str(CONV)
    assert res.file_id == str(state["file"].id)
    assert stored == [] and db.added == []


async def test_a_shared_artifact_is_copied_into_a_new_conversation_of_the_reader(wired):
    _state, stored = wired
    reader = _user()
    db = _Db(OWNER)
    res = await _chat(reader, db, file_id=str(uuid.uuid4()))
    assert res.created is True
    [conv] = db.added
    assert conv.user_id == reader.id
    assert conv.title == "Chat: rule.sigma"
    assert res.conversation_id == str(conv.id)
    [write] = stored
    assert write["user_id"] == str(reader.id)
    assert write["conversation_id"] == str(conv.id)
    assert write["filename"] == "rule.sigma"
    assert write["raw_bytes"] == b"title: rule"
    assert write["source"] == "chat"


async def test_a_page_text_opens_as_the_callers_own_artifact(wired):
    _state, stored = wired
    res = await _chat(_user(), _Db(None), filename="T1059.kql", content="SecurityEvent | take 1")
    assert res.created is True and res.filename == "T1059.kql"
    [write] = stored
    assert write["raw_bytes"] == b"SecurityEvent | take 1"


async def test_an_outsider_gets_the_unknown_file(wired):
    state, stored = wired
    state["readable"] = False
    with pytest.raises(HTTPException) as err:
        await _chat(_user(), _Db(OWNER), file_id=str(uuid.uuid4()))
    assert err.value.status_code == 404
    assert stored == []


async def test_formats_and_the_cap(wired):
    state, stored = wired
    state["file"] = _file("report.pdf")
    with pytest.raises(HTTPException) as err:
        await _chat(_user(), _Db(OWNER), file_id=str(uuid.uuid4()))
    assert err.value.status_code == 422
    with pytest.raises(HTTPException) as err:
        await _chat(_user(), _Db(None), filename="a.md", content="x" * (ARTIFACT_MAX_CHARS + 1))
    assert err.value.status_code == 413
    with pytest.raises(HTTPException) as err:
        await _chat(_user(), _Db(None), filename="a.md")
    assert err.value.status_code == 422
    assert stored == []
