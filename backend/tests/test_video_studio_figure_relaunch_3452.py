"""A whole render keeps each figure as its own: a relaunch on the next release plays it, never draws it again (#3452).

The production read of 4 Dec 2026: a deploy relaunched a whole render and its new worker drew its 1,419 figure
frames again (0 served from kept drawings) before its first frame, because a figure's key holds the release.

* a whole render's figure is kept under the render's own key, which holds no release;
* a relaunch on another worker of the next release plays that drawing, with no page opened;
* a scene preview's window part is never kept as a render's own;
* a figure missing a picture its person may read is never kept as a render's own either.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.core.config import settings
from app.services.video_studio import figure_cache, figures
from tests.test_video_studio_figure_cache import (  # noqa: F401
    FPS,
    LENGTH,
    PICTURE_ID,
    SCENE,
    VIDEO_ID,
    _document,
    _source,
    world,
)

RENDER_ID = "00000000-0000-0000-0000-000000003452"


def _draw(workdir: Path, *, render_id: str | None = RENDER_ID, span=None, readable=frozenset(), source=None):
    source = source or _source()
    drawing = figures.Drawing()
    path, _clip = asyncio.run(
        figures.draw(
            source,
            _document(source),
            user=None,
            scene=SCENE,
            length=LENGTH,
            words=None,
            fps=FPS,
            viewport=(1920, 1080),
            scale=1,
            workdir=workdir,
            video_id=VIDEO_ID,
            readable=readable,
            span=span,
            drawing=drawing,
            render_id=render_id,
        )
    )
    return path, drawing


def _own_key(render: str | None = RENDER_ID) -> str:
    source = _source()
    return figures.render_key(
        source,
        _document(source),
        scene=SCENE,
        length=LENGTH,
        words=None,
        safe=dict(figures.NO_SAFE_AREA),
        viewport=(1920, 1080),
        scale=1,
        fps=FPS,
        render=render,
    )


def test_the_renders_own_key_holds_no_release(monkeypatch):
    monkeypatch.setattr(settings, "app_version", "1.261204.0-dev.aaaaaaa")
    before, shared_before = _own_key(), _own_key(None)
    monkeypatch.setattr(settings, "app_version", "1.261204.0-dev.bbbbbbb")
    assert _own_key() == before
    assert _own_key(None) != shared_before
    assert _own_key("another-render") != before


def test_a_relaunch_on_the_next_release_plays_the_figure_its_first_attempt_drew(world, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "app_version", "1.261204.0-dev.aaaaaaa")
    _draw(tmp_path / "attempt-1")
    assert world.opened == 1 and len(world.shot) == 30
    assert figure_cache.object_name(VIDEO_ID, _own_key()) in world.store.objects
    # A deploy: the next release, another worker with an empty disk.
    monkeypatch.setattr(settings, "app_version", "1.261204.0-dev.bbbbbbb")
    monkeypatch.setattr(figure_cache, "ROOT", tmp_path / "next-worker-figures")
    world.shot = []
    path, drawing = _draw(tmp_path / "attempt-2")
    assert world.opened == 1 and world.shot == []
    assert (drawing.drawn, drawing.reused) == (0, round(LENGTH * FPS))
    assert Path(path).read_bytes().startswith(b"mp4:f00000.jpg")


def test_without_a_render_the_next_release_draws_the_figure_again(world, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "app_version", "1.261204.0-dev.aaaaaaa")
    _draw(tmp_path / "preview-1", render_id=None)
    monkeypatch.setattr(settings, "app_version", "1.261204.0-dev.bbbbbbb")
    monkeypatch.setattr(figure_cache, "ROOT", tmp_path / "next-worker-figures")
    _draw(tmp_path / "preview-2", render_id=None)
    assert world.opened == 2


def test_a_window_part_is_never_kept_as_the_renders_own(world, tmp_path):  # noqa: F811
    _draw(tmp_path / "neighbour", span=(2.4, 3.0))
    assert figure_cache.object_name(VIDEO_ID, _own_key()) not in world.store.objects


def test_a_figure_missing_a_readable_picture_is_never_kept_as_the_renders_own(world, tmp_path):  # noqa: F811
    source = _source()
    with_picture = figures.FigureSource(source.kind, source.slide, None, frozenset({PICTURE_ID}))
    world.asks, world.missing = [PICTURE_ID], {PICTURE_ID}
    _draw(tmp_path / "hiccup", readable=frozenset({PICTURE_ID}), source=with_picture)
    assert not world.store.objects
