"""A page navigation held then cut is no synthesised motion (#3372, second retest).

A click that opens another page paints the old page, a blank one, a loader ring growing frame to frame, then the new
page settling: seven or eight pictures, more than ``transition_pacing.MOST_HELD_STATES``, so the held swap rule did not
apply and the save check refused the scene as ``synthesised_transition`` though every frame shown was one the browser
painted. Now a held window of a step that changed the page (``scroll_pacing.changes_page``) is kept when the worker's
quota held nothing back over it (``scroll_pacing.navigation_load_kept``). The same frames on a step that stayed on its
page, or a load the quota starved, are still said.
"""

from __future__ import annotations

import numpy as np
from PIL import Image

from app.services.video_studio import scroll_pacing, transition_pacing

VIEW = (640, 360)


def _text_page(seed: int, *, header: bool = True) -> np.ndarray:
    """A page of text marks laid out by *seed*: two seeds are two contents swapped in place."""
    page = np.full((VIEW[1], VIEW[0], 3), 240, dtype=np.uint8)
    if header:
        page[0:40, :] = (40, 52, 80)
    rng = np.random.default_rng(seed)
    for y in range(70, 330, 40):
        x = 30
        while x < 600:
            width = int(rng.integers(20, 60))
            page[y : y + 14, x : x + width] = (30, 30, 40)
            x += width + int(rng.integers(8, 16))
    return page


def _blank() -> np.ndarray:
    return np.full((VIEW[1], VIEW[0], 3), 255, dtype=np.uint8)


def _loader(radius: int) -> np.ndarray:
    """A blank page with a loader ring of *radius* in its middle."""
    page = _blank()
    yy, xx = np.ogrid[: VIEW[1], : VIEW[0]]
    distance = np.sqrt((yy - VIEW[1] / 2) ** 2 + (xx - VIEW[0] / 2) ** 2)
    page[(distance <= radius) & (distance >= radius - 6)] = (60, 90, 200)
    return page


def _settled(seed: int, *, chips: bool) -> np.ndarray:
    page = _text_page(seed)
    if chips:
        for x in range(30, 400, 90):
            page[48:62, x : x + 70] = (90, 110, 160)
    return page


class _Kept:
    def __init__(self) -> None:
        self.names: list[str] = []

    def write(self, _picture, name: str) -> None:
        self.names.append(name)

    def flush(self) -> None:
        return None


def _navigation_load(tmp_path, *, held_back: float, url: str = "/dashboard/notifications") -> list[dict]:
    """The bell click of the retest: the old page, a blank page, a loader ring growing, the new page without its
    chips, then with them, painted at about 12 fps at the screencast's rate, the quota holding *held_back* back."""
    pictures = [
        _text_page(3),
        _text_page(3),
        _blank(),
        _loader(8),
        _loader(20),
        _loader(36),
        _settled(9, chips=False),
        _settled(9, chips=True),
        _settled(9, chips=True),
    ]
    times = [0.9, 1.05, 1.2, 1.28, 1.36, 1.45, 1.6, 1.9, 3.2]
    frames = []
    for k, (picture, t) in enumerate(zip(pictures, times, strict=True)):
        name = f"f{k:06d}.png"
        Image.fromarray(picture).save(tmp_path / name)
        frames.append((t, name))
    reader = scroll_pacing.Keyframes(str(tmp_path), frames)
    events = [
        {
            "step": 25,
            "action": "click",
            "ok": True,
            "url_before": "/dashboard/playbooks/1",
            "url": url,
            "motion": [[1.0, 3.0, "span.MuiSkeleton-root"]],
        }
    ]
    transition_pacing.pace_transitions(reader, times, events, fps=30, writer=_Kept())
    scroll_pacing.mark_quota(events, [[0.0, 4.0, held_back]], fps=30)
    return events


def test_a_held_navigation_load_with_a_loader_is_not_synthesised(tmp_path):
    events = _navigation_load(tmp_path, held_back=0.0)
    [window] = events[0]["motion"]
    assert window["paced"] and window["held_not_blended"]
    # More states than a held swap allows: the held swap rule alone would still say it.
    assert not window.get("held_states") and not window.get("discrete")
    assert not scroll_pacing.held_swap_kept(window)
    assert scroll_pacing.navigation_load_kept(window, events[0])
    assert scroll_pacing.synthesised_transitions(events, fps=30) == []


def test_a_navigation_load_the_capture_kept_short_is_still_synthesised(tmp_path):
    events = _navigation_load(tmp_path, held_back=0.0)
    [window] = events[0]["motion"]
    window["page_drew"] = 30.0
    assert not scroll_pacing.navigation_load_kept(window, events[0])
    [found] = scroll_pacing.synthesised_transitions(events, fps=30)
    assert found["step"] == 25


def test_the_same_frames_on_a_step_that_stayed_on_its_page_are_still_synthesised(tmp_path):
    events = _navigation_load(tmp_path, held_back=0.0, url="/dashboard/playbooks/1")
    [window] = events[0]["motion"]
    assert not scroll_pacing.navigation_load_kept(window, events[0])
    [found] = scroll_pacing.synthesised_transitions(events, fps=30)
    assert found["step"] == 25


def test_a_navigation_load_the_quota_starved_is_still_synthesised(tmp_path):
    events = _navigation_load(tmp_path, held_back=0.6)
    [window] = events[0]["motion"]
    assert not scroll_pacing.navigation_load_kept(window, events[0])
    [found] = scroll_pacing.synthesised_transitions(events, fps=30)
    assert found["step"] == 25 and found["cause"].startswith("starved")


def test_only_a_held_window_of_a_page_change_is_kept():
    event = {"url_before": "/a", "url": "/b"}
    held = {"paced": True, "held_not_blended": True, "held": 40, "quota_held_back": 0.0}
    assert scroll_pacing.navigation_load_kept(held, event)
    # Blended: motion drawn from keyframes, judged.
    assert not scroll_pacing.navigation_load_kept({**held, "held_not_blended": False}, event)
    # Quota unread or a starved window over it: no proof.
    assert not scroll_pacing.navigation_load_kept({k: v for k, v in held.items() if k != "quota_held_back"}, event)
    assert not scroll_pacing.navigation_load_kept({**held, "starved_window": [1.0, 2.0]}, event)
    # The capture kept fewer frames than the page drew (capture short): a missing-frame refusal, never kept.
    assert not scroll_pacing.navigation_load_kept({**held, "page_drew": 30.0}, event)
    # A scroll is never a page load.
    assert not scroll_pacing.navigation_load_kept({**held, "scroller": "window"}, event)
    assert scroll_pacing.changes_page({"tab_opened": {"index": 1}})
    assert not scroll_pacing.changes_page({"url": "/b"})
    assert not scroll_pacing.changes_page({"url_before": "/a", "url": "/a"})
