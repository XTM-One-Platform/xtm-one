"""The take's gate replay keeps every frame of a paced page scroll (#3401).

A window scroll under a translucent sticky top bar dropped two seconds of frames (take 5e6a81b7, step 15): played at
``capture_rate.GATE_SPEEDS`` 6 the content moved by nearly its own repeat between two samples, so a sample matched the
one two steps back and the replay read a flicker that leaves and comes back. A paced page scroll is drawn from
captured frames and never compressed by a scene: the replay leaves it whole. Outside it, and on a canvas wheel, the
same pictures are still dropped.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from app.services.video_studio import capture_rate

FPS = 60
COUNT = 240
#: Pixels the page moves per take frame, and the repeat of its content: 12 frames (one sample at speed 6) move it by
#: half the repeat, so every second sample shows the picture of two samples back.
STEP_PX = 2.5
PERIOD_PX = 60


def _page(path: Path, offset: float) -> None:
    """A dashboard scrolled by *offset* px: cards repeating every :data:`PERIOD_PX`, under a sticky top bar that shows
    the content through a blur (``backdrop-filter``)."""
    width, height = 384, 216
    image = Image.new("RGB", (width, height), (12, 18, 30))
    draw = ImageDraw.Draw(image)
    shift = round(offset)
    for top in range(-PERIOD_PX * 2, height + PERIOD_PX, PERIOD_PX):
        y = top - shift % PERIOD_PX
        for band in range(6):
            level = 40 + band * 30
            draw.rectangle((16, y + band * 5, width - 16, y + band * 5 + 4), fill=(level, level + 10, level + 30))
    band = image.crop((0, 0, width, 34)).filter(ImageFilter.GaussianBlur(4))
    tinted = Image.blend(band, Image.new("RGB", band.size, (20, 26, 40)), 0.4)
    image.paste(tinted, (0, 0))
    ImageDraw.Draw(image).text((20, 10), "CTEM Command Center", fill=(230, 235, 245))
    image.save(path, format="JPEG", quality=95)


def _take(tmp_path: Path) -> list[tuple[float, str]]:
    frames = []
    for k in range(COUNT):
        name = f"p{k:06d}.jpg"
        _page(tmp_path / name, k * STEP_PX)
        frames.append((round(k / FPS, 6), name))
    return frames


def _scroll(scroller: str) -> list[dict]:
    return [
        {
            "step": 15,
            "action": "scroll",
            "t0": 0.0,
            "scrolls": [{"t": [0.0, (COUNT - 1) / FPS], "scroller": scroller, "paced": True, "painted": 56.35}],
        }
    ]


def test_a_paced_window_scroll_under_a_sticky_bar_keeps_every_frame(tmp_path: Path) -> None:
    frames = _take(tmp_path)
    kept, flashes = capture_rate._gate_flickers(frames, _scroll("window"), tmp_path, capture_rate.MOST_FLASHES)
    assert kept == frames
    assert flashes == []


def test_the_same_pictures_outside_a_paced_scroll_are_still_dropped(tmp_path: Path) -> None:
    # The page scroll is what spares them: the replay still reads the return, and a click step keeps none of it.
    frames = _take(tmp_path)
    events = [{"step": 5, "action": "click", "t0": 0.0}]
    kept, flashes = capture_rate._gate_flickers(frames, events, tmp_path, capture_rate.MOST_FLASHES)
    assert len(kept) < len(frames)
    assert flashes and all(f["test"] == "gate replay" for f in flashes)


def test_a_canvas_wheel_is_still_read(tmp_path: Path) -> None:
    # A wheel over a canvas zooms from keyframes: an earlier keyframe coming back there flickers on the render.
    frames = _take(tmp_path)
    kept, flashes = capture_rate._gate_flickers(frames, _scroll("canvas"), tmp_path, capture_rate.MOST_FLASHES)
    assert len(kept) < len(frames)
    assert flashes


def test_page_scrolls_lists_the_paced_window_and_element_scrolls_only() -> None:
    events = [
        {"step": 1, "scrolls": [{"t": [1.0, 2.0], "scroller": "window", "paced": True}]},
        {"step": 2, "scrolls": [{"t": [3.0, 4.0], "scroller": "element", "paced": True}]},
        {"step": 3, "scrolls": [{"t": [5.0, 6.0], "scroller": "window", "paced": False}]},
        {"step": 4, "scrolls": [{"t": [7.0, 8.0], "scroller": "canvas", "paced": True}]},
        {"step": 5, "scrolls": [[9.0, 10.0]]},
    ]
    assert capture_rate.page_scrolls(events) == [(1.0, 2.0), (3.0, 4.0)]
