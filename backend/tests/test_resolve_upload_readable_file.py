# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""A file-taking tool forwards a stored file the acting user may read, even when the turn never held it (#4098).

``FileContext.resolve_upload`` is the bridge every upload tool (upload_notion_file, the Microsoft and Google
uploads, the declarative HTTP executor...) reads a ``file_id`` through. A full id outside the turn's context is
resolved for the person the work is done for: a file they own, or a Video Studio render's MP4, captions or poster
of a video they can open. Nobody bound, or nothing readable: refused as before.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.llm.base import FileRef
from app.llm.provider_access import acting_for
from app.services import work_item_files
from app.tools.base import FileContext

pytestmark = pytest.mark.asyncio

_USER = str(uuid.uuid4())
_RENDER_MP4 = str(uuid.uuid4())


def _ref(file_id: str, name: str = "film.mp4", content_type: str = "video/mp4") -> FileRef:
    return FileRef.from_bytes(data=b"mp4-bytes", filename=name, content_type=content_type, file_id=file_id)


@pytest.fixture(autouse=True)
def _no_roi(monkeypatch):
    async def _noop(_pairs):
        return None

    import app.services.roi_chat_records as roi

    monkeypatch.setattr(roi, "record_attached", _noop)


async def test_a_readable_file_outside_the_turn_is_forwarded_and_joins_the_context(monkeypatch):
    seen: list[tuple[str, str]] = []

    async def _readable(file_id, user_id):
        seen.append((file_id, user_id))
        return _ref(_RENDER_MP4) if file_id == _RENDER_MP4 else None

    monkeypatch.setattr(work_item_files, "load_readable_file_ref", _readable)
    context = FileContext()
    with acting_for(_USER):
        resolved = await context.resolve_upload(_RENDER_MP4)
    assert resolved == (b"mp4-bytes", "film.mp4", "video/mp4")
    assert seen == [(_RENDER_MP4, _USER)]
    # Fetched to read, never a deliverable: a later call of the turn finds it in the context.
    assert context.get(_RENDER_MP4) is not None
    assert context.is_fetched(_RENDER_MP4)


async def test_nobody_bound_is_refused_without_a_lookup(monkeypatch):
    async def _readable(_file_id, _user_id):  # pragma: no cover - must not be called
        raise AssertionError("looked up without an acting user")

    monkeypatch.setattr(work_item_files, "load_readable_file_ref", _readable)
    with acting_for(None):
        assert await FileContext().resolve_upload(_RENDER_MP4) is None


async def test_a_file_the_user_cannot_read_is_refused(monkeypatch):
    async def _readable(_file_id, _user_id):
        return None

    monkeypatch.setattr(work_item_files, "load_readable_file_ref", _readable)
    with acting_for(_USER):
        assert await FileContext().resolve_upload(_RENDER_MP4) is None


async def test_a_file_the_turn_holds_never_reads_the_store(monkeypatch):
    async def _readable(_file_id, _user_id):  # pragma: no cover - must not be called
        raise AssertionError("the context holds it")

    monkeypatch.setattr(work_item_files, "load_readable_file_ref", _readable)
    held = str(uuid.uuid4())
    context = FileContext.from_file_refs([_ref(held, "deck.pdf", "application/pdf")])
    with acting_for(_USER):
        assert await context.resolve_upload(held) == (b"mp4-bytes", "deck.pdf", "application/pdf")


async def test_load_readable_prefers_an_owned_file(monkeypatch):
    owned = _ref(_RENDER_MP4)

    async def _owned(file_id, user_id):
        return owned, None

    monkeypatch.setattr(work_item_files, "load_owned_file_ref", _owned)
    assert await work_item_files.load_readable_file_ref(_RENDER_MP4, _USER) is owned


async def test_load_readable_refuses_a_prefix_or_a_filename(monkeypatch):
    async def _owned(_file_id, _user_id):  # pragma: no cover - must not be called
        raise AssertionError("a prefix or a name is never looked up outside the turn")

    monkeypatch.setattr(work_item_files, "load_owned_file_ref", _owned)
    assert await work_item_files.load_readable_file_ref(_RENDER_MP4[:8], _USER) is None
    assert await work_item_files.load_readable_file_ref("film.mp4", _USER) is None
    assert await work_item_files.load_readable_file_ref(_RENDER_MP4, None) is None


class _Session:
    """An ``async_session()`` stand-in: ``get`` answers the acting user."""

    def __init__(self, user):
        self._user = user

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def get(self, _model, _key):
        return self._user


@pytest.mark.parametrize("visible", [True, False])
async def test_load_readable_takes_a_render_asset_of_a_visible_video_only(monkeypatch, visible):
    import app.core.database as database
    import app.services.video_studio.projects as projects

    async def _owned(_file_id, _user_id):
        return None, None

    async def _render(_db, file_id, user):
        assert str(file_id) == _RENDER_MP4 and user.id == uuid.UUID(_USER)
        return SimpleNamespace(id=uuid.uuid4()) if visible else None

    row = SimpleNamespace(marker="row")

    async def _rows(ids):
        return {i: row for i in ids}

    monkeypatch.setattr(work_item_files, "load_owned_file_ref", _owned)
    monkeypatch.setattr(projects, "visible_render_asset", _render)
    monkeypatch.setattr(work_item_files, "_stored_rows", _rows)
    monkeypatch.setattr(database, "async_session", lambda: _Session(SimpleNamespace(id=uuid.UUID(_USER))))
    monkeypatch.setattr(FileRef, "from_attachment", staticmethod(lambda r: ("ref", r)))
    result = await work_item_files.load_readable_file_ref(_RENDER_MP4, _USER)
    assert result == (("ref", row) if visible else None)
