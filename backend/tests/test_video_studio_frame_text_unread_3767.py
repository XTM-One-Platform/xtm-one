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

"""A demo frame whose read gave no text is not read again by every check, and a render-cache miss is not a
warning (#3767: the same frame-text keys missed and re-read on every content check in production)."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from app.services import file_storage as file_storage_module
from app.services.video_studio import demo_grammar, render_cache


@pytest.fixture(autouse=True)
def _nothing_unread() -> Iterator[None]:
    demo_grammar._UNREAD.clear()
    yield
    demo_grammar._UNREAD.clear()


async def test_frames_that_gave_no_text_are_remembered_and_the_read_ones_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept: dict[str, object] = {}

    async def read(_user: object, _frames: dict) -> dict:
        return {("take", 1.0): "Graph view"}

    async def put_json(_kind: str, digest: str, value: object) -> None:
        kept[digest] = value

    monkeypatch.setattr(demo_grammar, "_read_frames", read)
    monkeypatch.setattr(render_cache, "put_json", put_json)
    frames = {("take", 1.0): ("file", "read-digest"), ("take", 2.0): ("file", "unread-digest")}

    assert await demo_grammar._read_and_keep("user", frames) == {("take", 1.0): "Graph view"}
    assert kept == {"read-digest": {"text": "Graph view"}}
    assert demo_grammar._recently_unread("unread-digest")
    assert not demo_grammar._recently_unread("read-digest")


async def test_a_failed_read_is_remembered_instead_of_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(_user: object, _frames: dict) -> dict:
        raise RuntimeError("no model")

    monkeypatch.setattr(demo_grammar, "_read_frames", broken)
    assert await demo_grammar._read_and_keep("user", {("take", 1.0): ("file", "d1")}) == {}
    assert demo_grammar._recently_unread("d1")


def test_an_unread_frame_is_read_again_after_the_retry_window() -> None:
    demo_grammar._UNREAD["d1"] = 100.0
    assert demo_grammar._recently_unread("d1", now=100.0 + demo_grammar.UNREAD_RETRY_SECONDS - 1)
    assert not demo_grammar._recently_unread("d1", now=100.0 + demo_grammar.UNREAD_RETRY_SECONDS + 1)
    assert demo_grammar._UNREAD == {}


async def test_a_render_cache_json_miss_is_not_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    asked: dict[str, object] = {}

    async def download(object_name: str, *, missing_ok: bool = False) -> bytes:
        asked["missing_ok"] = missing_ok
        raise file_storage_module.FileNotFoundInStorageError(object_name)

    monkeypatch.setattr(render_cache, "ROOT", tmp_path)
    monkeypatch.setattr(file_storage_module.file_storage, "download", download)
    with caplog.at_level(logging.WARNING):
        assert await render_cache.get_json("frame-text", "absent") is None
    assert asked == {"missing_ok": True}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
