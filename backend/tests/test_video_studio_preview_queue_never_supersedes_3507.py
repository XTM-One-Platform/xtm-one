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

"""#3507: the preview plan never queues a scene preview over one already in flight.

A scene preview start replaces the scene's preview in progress. Each worker queued its own once per digest, so on a
film whose plan is polled across workers the previews of one scene cancelled each other and its piece stayed
``previewing`` for good (t2-validate of cce4e62c, read 18:41 to 18:45Z on 6 Dec 2026): the one stream never took over.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from app.services.video_studio import preview_picture


def _run_queue(monkeypatch: pytest.MonkeyPatch, *, in_flight: bool) -> list[str]:
    import app.core.database as database
    from app.services.video_studio import projects

    started: list[str] = []

    class _Session:
        async def get(self, _model, ident):
            return SimpleNamespace(id=ident)

        async def commit(self):
            return None

    @contextlib.asynccontextmanager
    async def session():
        yield _Session()

    async def flight(_db, _project_id, _scene_id):
        return in_flight

    async def start(_db, _project, _user, *, scene):
        started.append(scene)
        return SimpleNamespace()

    async def run_started(_started):
        return None

    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(preview_picture, "_preview_in_flight", flight)
    monkeypatch.setattr(projects, "start_scene_render", start)
    monkeypatch.setattr(projects, "run_started", run_started)
    monkeypatch.setattr(preview_picture, "_QUEUED", {})
    monkeypatch.setattr(preview_picture, "_PREVIEWING", {})
    monkeypatch.setattr(preview_picture, "_GATE", None)

    async def go() -> None:
        preview_picture._queue_preview("d" * 40, "project", "user", "t2-validate")
        await asyncio.gather(*preview_picture._PREVIEWING.values())

    asyncio.run(go())
    return started


def test_a_scene_preview_in_flight_is_never_replaced_by_the_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _run_queue(monkeypatch, in_flight=True)

    assert started == []
    # Not kept as queued: a later plan asks again once the one in flight has ended.
    assert "d" * 40 not in preview_picture._QUEUED
    assert preview_picture._PREVIEWING == {}


def test_a_scene_with_no_preview_in_flight_gets_one(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _run_queue(monkeypatch, in_flight=False)

    assert started == ["t2-validate"]
    assert "d" * 40 in preview_picture._QUEUED
