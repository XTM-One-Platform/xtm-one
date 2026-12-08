"""A person a video is shared with saves, previews and renders it with its owner's scene files (#4209).

A video's scene pictures are its owner's conversation files: ``can_read_file``
granted them to their owner and to the conversation's readers only, so every
save, preview and render by a person the video was shared with was refused
``no file ... you can read`` on every scene the owner made. Now:

* ``can_read_file`` grants a file a video the requester may OPEN names
  (``video_projects.asset_refs``), the twin of the deck path; a stranger still
  gets the unknown-file answer;
* ``verify_references`` does not verify again against the writer a file or an
  AI shot the stored spec already names; a NEW one is verified as before, so a
  shared editor cannot bring in a file or a shot no video they can open names.

Every actor is an ordinary user. ``integration``-marked and skips when
PostgreSQL is unreachable, like its neighbours.
"""

from __future__ import annotations

import uuid

import pytest

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.models.chat import Conversation
from app.models.file_attachment import FileAttachment
from app.models.user import User
from app.models.video_studio import JOB_READY, VideoClip, VideoProject
from app.services.file_access import can_read_file
from app.services.video_studio import projects
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = [pytest.mark.integration]


def _scratch(name: str):
    return scratch_database(name, tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True)


def _user(email: str) -> User:
    return User(id=uuid.uuid4(), email=email, hashed_password="x", full_name=email.split("@")[0], role="user")


def _file(owner: User, conversation: Conversation, name: str) -> FileAttachment:
    return FileAttachment(
        id=uuid.uuid4(),
        user_id=owner.id,
        conversation_id=conversation.id,
        filename=name,
        content_type="image/png",
        size=10,
        s3_object_name=f"files/{uuid.uuid4()}.png",
        source="generated",
    )


def _clip(owner: User) -> VideoClip:
    return VideoClip(
        user_id=owner.id, provider="gemini", model="veo-3", prompt="A cow", params={}, status=JOB_READY
    )


def _spec(files: list[FileAttachment], clip: VideoClip) -> dict:
    return {
        "title": "Academy lesson",
        "scenes": [
            {"id": "intro", "type": "image", "file_id": str(files[0].id)},
            {"id": "shot", "type": "clip", "clip_id": str(clip.id)},
            {"id": "end", "type": "statement", "lines": ["Bye"], "backdrop": {"file_id": str(files[1].id)}},
        ],
    }


async def _world(db):
    """The owner's video shared for edit with one person; a stranger; the stranger's own file and shot."""
    owner, editor, stranger = _user("ada@filigran.io"), _user("grace@filigran.io"), _user("alan@filigran.io")
    db.add_all([owner, editor, stranger])
    await db.flush()
    chat = Conversation(id=uuid.uuid4(), user_id=owner.id, title="Owner's chat")
    elsewhere = Conversation(id=uuid.uuid4(), user_id=stranger.id, title="Stranger's chat")
    db.add_all([chat, elsewhere])
    await db.flush()
    files = [_file(owner, chat, "intro.png"), _file(owner, chat, "end.png")]
    foreign = _file(stranger, elsewhere, "foreign.png")
    clip, foreign_clip = _clip(owner), _clip(stranger)
    db.add_all([*files, foreign, clip, foreign_clip])
    await db.flush()
    video = VideoProject(
        user_id=owner.id,
        title="Academy lesson",
        spec=_spec(files, clip),
        shared_user_ids=[str(editor.id)],
        shared_user_permissions={str(editor.id): "config"},
    )
    db.add(video)
    await db.commit()
    return owner, editor, stranger, files, foreign, clip, foreign_clip, video


async def test_a_shared_editor_reads_the_owner_s_scene_files_and_a_stranger_does_not() -> None:
    async with _scratch("video_shared_files_read") as scratch, scratch.sessions() as db:
        owner, editor, stranger, files, foreign, *_ = await _world(db)
        for row in files:
            assert await can_read_file(row, owner, db)
            assert await can_read_file(row, editor, db)
            # A stranger gets the unknown-file answer: no video they can open names it.
            assert not await can_read_file(row, stranger, db)
        # The grant follows a video: a file no visible video names stays its owner's.
        assert not await can_read_file(foreign, editor, db)


async def test_a_shared_editor_saves_and_previews_the_video_with_the_owner_s_files_and_shots() -> None:
    async with _scratch("video_shared_files_save") as scratch, scratch.sessions() as db:
        _owner, editor, _stranger, _files, _foreign, _clip_row, _foreign_clip, video = await _world(db)
        held = dict(video.spec)
        # The edit the save and the preview verify: the stored scenes, one retitled.
        draft = {**held, "title": "Academy lesson, take 2"}
        assert await projects.verify_references(db, draft, editor, held=held) == []
        # A render reads each picture through the same contract: granted to the editor.
        assert await projects.verify_references(db, held, editor, held=held) == []


async def test_a_shared_editor_cannot_bring_in_a_foreign_file_or_shot() -> None:
    async with _scratch("video_shared_files_foreign") as scratch, scratch.sessions() as db:
        _owner, editor, _stranger, _files, foreign, _clip_row, foreign_clip, video = await _world(db)
        held = dict(video.spec)
        draft = {
            **held,
            "scenes": [
                *held["scenes"],
                {"id": "theirs", "type": "image", "file_id": str(foreign.id)},
                {"id": "their-shot", "type": "clip", "clip_id": str(foreign_clip.id)},
            ],
        }
        found = await projects.verify_references(db, draft, editor, held=held)
        assert sorted((problem.path, problem.message) for problem in found) == [
            ("clip_id", f"no clip {foreign_clip.id} you can use"),
            ("file_id", f"no file {foreign.id} you can read"),
        ]


async def test_a_stranger_cannot_use_the_owner_s_files_or_shots_in_a_video_of_their_own() -> None:
    async with _scratch("video_shared_files_stranger") as scratch, scratch.sessions() as db:
        _owner, _editor, stranger, files, _foreign, clip, _foreign_clip, _video = await _world(db)
        found = await projects.verify_references(db, _spec(files, clip), stranger, held=None)
        assert sorted(problem.path for problem in found) == ["clip_id", "file_id", "file_id"]
