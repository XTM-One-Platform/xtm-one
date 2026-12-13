"""A canvas still repainting is never judged settled on a frame painted before it could have stood still.

The settle watch read a canvas's stillness on the clock alone: on a starved runner the screencast hands the same frame
over for seconds, the canvas reads unchanged on it, and the wait settled while the graph still moved (CI run
49155728050, ``test_a_canvas_repainting_is_settled_once_its_pixels_stop_changing[None]``). Proven here without a
browser:

* reads of a frame painted before the canvas could have stood ``still_needed`` never settle it, however long it stalls;
* a frame painted that long after its last move, showing it unchanged, settles it at that move;
* a frame painted before one already read (a capture taken meanwhile) changes nothing.
"""

from __future__ import annotations

import numpy as np

from app.services.video_studio import page_settle
from app.services.video_studio.page_settle import PageRead, PageWatch

CANVAS = "canvas#network"
BOX = (20.0, 120.0, 900.0, 500.0)
KEY = page_settle.canvas_key(CANVAS, BOX)


def _graph(shift: int) -> np.ndarray:
    crop = np.full((100, 180), 20, dtype=np.int16)
    crop[40:60, shift : shift + 20] = 200
    return crop


def _read(watch: PageWatch, t: float, shift: int, frame_t: float) -> None:
    watch.observe(PageRead(t=t, changed=0.0, canvases=((CANVAS, BOX),)), {KEY: _graph(shift)}, frame_t=frame_t)


def _moving(watch: PageWatch, until: float) -> float:
    t = 1.0
    while t < until:
        _read(watch, t, round(t * 40) % 150, frame_t=t)
        t = round(t + page_settle.SAMPLE_SECONDS, 2)
    return t


def test_reads_of_a_stalled_frame_never_settle_a_canvas_still_repainting() -> None:
    watch = PageWatch(began=1.0)
    t = _moving(watch, 2.0)
    moved = watch.canvas_moved
    assert moved is not None
    # The screencast stalls on the last frame of the move: the canvas reads unchanged on every read, for 3 s.
    for _ in range(15):
        _read(watch, t, round(moved * 40) % 150, frame_t=moved)
        assert watch.settled_at(t) is None and "a canvas still repainting" in watch.moving(t), t
        t = round(t + page_settle.SAMPLE_SECONDS, 2)


def test_a_frame_painted_its_still_time_after_the_move_settles_it_there() -> None:
    watch = PageWatch(began=1.0)
    t = _moving(watch, 2.0)
    moved = watch.canvas_moved
    assert moved is not None
    fresh = round(moved + watch.still_needed(), 2)
    _read(watch, t, round(moved * 40) % 150, frame_t=fresh)
    later = round(max(t, fresh) + page_settle.SAMPLE_SECONDS, 2)
    assert watch.settled_at(later) == moved
    assert watch.moving(later) == []


def test_an_older_frame_after_a_fresh_capture_changes_nothing() -> None:
    watch = PageWatch(began=1.0)
    t = _moving(watch, 2.0)
    moved = watch.canvas_moved
    assert moved is not None
    fresh = round(moved + watch.still_needed(), 2)
    _read(watch, t, round(moved * 40) % 150, frame_t=fresh)
    # The screencast's stale frame, older than the capture, now shows another picture: it is not read.
    _read(watch, round(t + 0.2, 2), 7, frame_t=moved)
    assert watch.canvas_moved == moved and watch.settled_at(round(max(t, fresh) + 0.4, 2)) == moved
