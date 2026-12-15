"""A render attempt the SIGKILL tests of issue #3452 run in a process of its own, then kill with no hand-back.

``python tests/video_studio_sigkill_child.py frames STORE WORKDIR RENDER_ID KILL_AT``
    draws the frames of the test document (``test_video_studio_render_stall._document``) as render RENDER_ID, the
    segments it closes stored in the directory store STORE, and kills its whole process group with SIGKILL once
    KILL_AT frames are encoded (0: never; the path of the silent video is printed last).

``python tests/video_studio_sigkill_child.py logos STORE WORKDIR RENDER_ID KILL_AT``
    runs the duplicate logo pass over the card of ``test_video_studio_duplicate_logo_overlay_8421``, its place kept
    beside render RENDER_ID after every sample, and kills itself with SIGKILL right after its KILL_AT-th place is
    stored (0: never). Each footage frame the pass asks for is printed ``asked N``; its findings ``found KIND SCENE``.

A SIGKILL is a pod killed past its grace period, a node lost, an OOM: no ``finally``, no hand-back, no lease released.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _say(line: str) -> None:
    """One line to the test that runs this process, written at once: a SIGKILL never flushes a buffer."""
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _die() -> None:
    sys.stdout.flush()
    os.killpg(os.getpgid(0), signal.SIGKILL)


async def _frames(workdir: str, render_id: str, kill_at: int) -> None:
    from app.services.builtin_tools.html_render import font_face_css
    from app.services.video_studio import compositor
    from app.services.video_studio.spec import QUALITY_PRESETS
    from tests.test_video_studio_render_stall import _document

    compositor.SEGMENT_SECONDS = 1
    drawn = 0

    def on_frame() -> None:
        nonlocal drawn
        drawn += 1
        _say(f"frame {drawn}")
        if kill_at and drawn >= kill_at:
            _die()

    video = await compositor.render_frames(
        _document(),
        compositor.CompositorAssets(),
        preset=QUALITY_PRESETS["draft"],
        output_size=(640, 360),
        workdir=workdir,
        font_css=font_face_css(),
        pages=1,
        on_frame=on_frame,
        render_id=render_id,
    )
    _say(f"video {video}")


async def _logos(workdir: str, render_id: str, kill_at: int) -> None:
    from types import SimpleNamespace
    from typing import Any, cast

    from app.services.video_studio import encoder, render, render_segments
    from tests.test_video_studio_duplicate_logo_overlay_8421 import (FPS,
                                                                     _card,
                                                                     _document,
                                                                     _mark,
                                                                     _wordmark)

    render.DUPLICATE_LOGO_PLACE_FRAMES = 1
    work = Path(workdir)
    work.mkdir(parents=True, exist_ok=True)
    assets = work / "assets"
    assets.mkdir(exist_ok=True)
    logo, mark, card = assets / "logo.png", assets / "mark.png", assets / "card.png"
    _wordmark().save(logo)
    _mark().save(mark)
    _card(overlay=True, watermark=True).save(card)

    async def extract_frames(path: str, numbers: list[int], *, fps: float, out_dir: str) -> dict[int, str]:
        for number in numbers:
            _say(f"asked {number}")
        return dict.fromkeys(numbers, str(card))

    setattr(encoder, "extract_frames", extract_frames)  # noqa: B010 - the child's whole life, as a monkeypatch
    stores = 0

    async def stored(path: Path) -> None:
        nonlocal stores
        await render_segments.keep_check_place(render_id, path)
        stores += 1
        if kill_at and stores >= kill_at:
            _die()

    place_path = work / render.DUPLICATE_LOGO_FILE
    await render_segments.restore_check_place(render_id, place_path)
    found = await render._duplicate_logos(
        SimpleNamespace(scenes=[]),
        _document(overlay=True),
        cast(Any, SimpleNamespace(assets=SimpleNamespace(images={"logo": str(logo), "mark": str(mark)}))),
        str(work / "render.mp4"),
        work,
        fps=FPS,
        span=None,
        scene_id=None,
        notes=[],
        place=render.DuplicateLogoPlace(place_path, "video-a", stored),
    )
    for finding, _proof in found:
        _say(f"found {finding.kind} {finding.scene_id}")


def main() -> None:
    mode, store, workdir, render_id, kill_at = sys.argv[1:6]
    from tests.video_studio_dir_store import install

    install(store)
    run = _frames if mode == "frames" else _logos
    asyncio.run(run(workdir, render_id, int(kill_at)))


if __name__ == "__main__":
    main()
