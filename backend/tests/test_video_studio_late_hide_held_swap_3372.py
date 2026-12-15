"""Loading placeholders in a take: hidden whenever they appear, and a held content swap is no synthesised motion (#3372).

A list that shows a skeleton while it loads painted it at about 12 fps; the recorder held and cut those frames and
the save check refused the scene as ``synthesised_transition``, though every frame was one the browser painted. And
``hide`` on the skeleton's selector did not reach the skeletons rendered after the start. Now the page stylesheet
holds from each document's start to its end and each step says how many elements it found hidden; ``freeze`` and
``reduced_motion`` keep decorative animations out of the gates; and a change held at the page's own frames made of a
few held states (placeholder, then the list) is a cut, never judged synthesised. A shimmer, a new picture every frame,
is still motion.
"""

from __future__ import annotations

import numpy as np
from app.services.video_studio import (capture, scroll_pacing, take_script,
                                       transition_pacing)
from app.services.video_studio.spec import TakeScript
from PIL import Image

VIEW = (640, 360)


def _list_page(state: str) -> np.ndarray:
    """A generic list page: a header, then grey placeholder bars (``placeholder``), nothing (``empty``) or rows of
    dark text marks (``rows``); *shade* moves the placeholder's highlight for a shimmer."""
    page = np.full((VIEW[1], VIEW[0], 3), 240, dtype=np.uint8)
    page[0:40, :] = (40, 52, 80)
    if state.startswith("placeholder"):
        shade = int(state.split(":")[1]) if ":" in state else 0
        for y in range(70, 330, 40):
            page[y : y + 20, 30:610] = (210, 210, 214)
            page[y : y + 20, 30 + shade : 130 + shade] = (232, 232, 236)
    elif state == "rows":
        rng = np.random.default_rng(7)
        for y in range(70, 330, 40):
            x = 30
            while x < 600:
                width = int(rng.integers(20, 60))
                page[y : y + 14, x : x + width] = (30, 30, 40)
                x += width + int(rng.integers(8, 16))
    return page


def _keyframes(tmp_path, pictures: list[np.ndarray], times: list[float]) -> scroll_pacing.Keyframes:
    frames = []
    for k, (picture, t) in enumerate(zip(pictures, times, strict=True)):
        name = f"f{k:06d}.png"
        Image.fromarray(picture).save(tmp_path / name)
        frames.append((t, name))
    return scroll_pacing.Keyframes(str(tmp_path), frames)


class _Kept:
    def __init__(self) -> None:
        self.names: list[str] = []

    def write(self, _picture, name: str) -> None:
        self.names.append(name)

    def flush(self) -> None:
        return None


# ── the synthesised gate ────────────────────────────────────────────────────────────────────────────────────────────


def test_a_placeholder_replaced_by_its_list_at_the_pages_own_frames_is_a_cut_not_synthesised(tmp_path):
    before, placeholder, rows = _list_page("empty"), _list_page("placeholder"), _list_page("rows")
    times = [0.9, 1.1, 2.0, 3.2]
    reader = _keyframes(tmp_path, [before, placeholder, rows, rows], times)
    events = [
        {
            "step": 2,
            "action": "click",
            "ok": True,
            "motion": [[1.0, 3.0, "ul.list"]],
            # The page drew under the take's rate and the capture kept every frame it drew.
            "page_frames": [1.1, 2.0],
        }
    ]
    transition_pacing.pace_transitions(reader, times, events, fps=30, writer=_Kept())
    [window] = events[0]["motion"]
    assert window["paced"] and window["held_not_blended"]
    assert window["page_limited"] is not None
    assert window["discrete"] is True
    assert scroll_pacing.synthesised_transitions(events, fps=30) == []


def test_a_shimmer_at_the_pages_own_frames_is_still_motion(tmp_path):
    # The placeholder's highlight moves every frame at 12 fps: a new picture each time, never held states.
    times = [0.9, *[1.0 + k / 12 for k in range(1, 24)], 3.2]
    pictures = [_list_page("empty"), *[_list_page(f"placeholder:{20 * k}") for k in range(1, 24)], _list_page("rows")]
    reader = _keyframes(tmp_path, pictures, times)
    events = [
        {
            "step": 2,
            "action": "click",
            "ok": True,
            "motion": [[1.0, 3.0, "ul.list"]],
            "page_frames": [t for t in times if 1.0 <= t <= 3.0],
        }
    ]
    transition_pacing.pace_transitions(reader, times, events, fps=30, writer=_Kept())
    [window] = events[0]["motion"]
    assert window["paced"]
    assert not window.get("discrete")


def _text_page(seed: int) -> np.ndarray:
    """A list page of text marks laid out by *seed*: two seeds are two contents swapped in place (a discrete change)."""
    page = np.full((VIEW[1], VIEW[0], 3), 240, dtype=np.uint8)
    page[0:40, :] = (40, 52, 80)
    rng = np.random.default_rng(seed)
    for y in range(70, 330, 40):
        x = 30
        while x < 600:
            width = int(rng.integers(20, 60))
            page[y : y + 14, x : x + width] = (30, 30, 40)
            x += width + int(rng.integers(8, 16))
    return page


def _bell_list_load(tmp_path, *, held_back: float) -> list[dict]:
    """The bell list of the #3372 retest: its placeholder held about 0.9 s, then the list, no count of the page's own
    frames (the window told by the screencast's rate), the worker's quota holding *held_back* seconds back over it."""
    times = [0.9, 1.1, 2.0, 3.2]
    # Three held states, so no plain cut (discrete_cut): the page before, the loading list held 0.9 s, the list.
    before, loading, rows = _text_page(3), _text_page(5), _text_page(7)
    reader = _keyframes(tmp_path, [before, loading, rows, rows], times)
    events = [{"step": 25, "action": "click", "ok": True, "motion": [[1.0, 3.0, "span.MuiSkeleton-root"]]}]
    transition_pacing.pace_transitions(reader, times, events, fps=30, writer=_Kept())
    scroll_pacing.mark_quota(events, [[0.0, 4.0, held_back]], fps=30)
    return events


def test_a_held_list_swap_at_the_screencast_rate_is_not_synthesised(tmp_path):
    events = _bell_list_load(tmp_path, held_back=0.0)
    [window] = events[0]["motion"]
    assert window["paced"] and window["held_not_blended"] and window["held_states"] is True
    assert window.get("page_limited") is None and window["screencast_rate"] == window["painted"]
    assert window["quota_held_back"] == 0.0
    assert scroll_pacing.held_swap_kept(window)
    assert scroll_pacing.synthesised_transitions(events, fps=30) == []


def test_a_held_list_swap_the_quota_starved_is_still_synthesised(tmp_path):
    events = _bell_list_load(tmp_path, held_back=0.6)
    [window] = events[0]["motion"]
    assert window["held_states"] is True and not scroll_pacing.held_swap_kept(window)
    [found] = scroll_pacing.synthesised_transitions(events, fps=30)
    assert found["step"] == 25 and found["cause"].startswith("starved")


def test_a_shimmer_at_the_screencast_rate_is_still_synthesised(tmp_path):
    times = [0.9, *[1.0 + k / 12 for k in range(1, 24)], 3.2]
    pictures = [_list_page("empty"), *[_list_page(f"placeholder:{20 * k}") for k in range(1, 24)], _list_page("rows")]
    reader = _keyframes(tmp_path, pictures, times)
    events = [{"step": 25, "action": "click", "ok": True, "motion": [[1.0, 3.0, "ul.list"]]}]
    transition_pacing.pace_transitions(reader, times, events, fps=30, writer=_Kept())
    scroll_pacing.mark_quota(events, [[0.0, 4.0, 0.0]], fps=30)
    [window] = events[0]["motion"]
    assert not window.get("held_states") and not window.get("discrete")


def test_held_steps_reads_a_few_held_states_and_refuses_a_new_picture_every_frame():
    a, b, c = (_list_page(s).mean(axis=2) for s in ("empty", "placeholder", "rows"))
    assert transition_pacing.held_steps([a, b, b, c], [1.0, 1.1, 1.5, 2.0])
    assert transition_pacing.held_steps([a, c], [1.0, 2.0])
    # A state between that stands under HELD_STEP_SECONDS is a frame of a motion, not a held state.
    assert not transition_pacing.held_steps([a, b, c], [1.0, 1.1, 1.15])
    # More states than MOST_HELD_STATES: motion.
    shimmer = [_list_page(f"placeholder:{20 * k}").mean(axis=2) for k in range(6)]
    assert not transition_pacing.held_steps([a, *shimmer, c], [1.0 + 0.4 * k for k in range(8)])
    # Same first and last picture: nothing changed.
    assert not transition_pacing.held_steps([a, b, a], [1.0, 1.5, 2.0])


def test_a_discrete_cut_with_no_state_between_is_unchanged():
    a, c = (_list_page(s).mean(axis=2) for s in ("empty", "rows"))
    assert transition_pacing.discrete_cut([a, a, c, c])
    assert not transition_pacing.discrete_cut([a, _list_page("placeholder").mean(axis=2), c])


# ── hide, freeze and reduced motion ─────────────────────────────────────────────────────────────────────────────────


def _script(**params) -> TakeScript:
    return TakeScript(steps=[{"action": "wait", "seconds": 1}], **params)


def test_freeze_and_reduced_motion_are_recording_parameters_kept_for_a_re_record():
    script = _script(hide=[".skeleton"], freeze=[" .pulse ", ""], reduced_motion=True)
    assert script.freeze == [".pulse"] and script.reduced_motion is True
    assert "freeze" in take_script.RECORDING_PARAMS and "reduced_motion" in take_script.RECORDING_PARAMS
    kept = take_script.submitted([{"action": "wait"}], {"freeze": [".pulse"], "reduced_motion": True})
    assert kept["params"] == {"freeze": [".pulse"], "reduced_motion": True}
    assert _script().freeze == [] and _script().reduced_motion is False


def test_the_page_stylesheet_hides_freezes_and_blurs():
    css = capture._page_css(_script(redact=[".email"], hide=[".skeleton", ".banner"], freeze=[".pulse"]))
    assert ".skeleton, .banner { display: none !important; visibility: hidden !important; }" in css
    assert ".pulse { animation-play-state: paused !important; transition: none !important; }" in css
    assert ".email { filter: blur(10px)" in css
    assert capture._page_css(_script()) == ""


def test_the_stylesheet_is_in_from_the_documents_start_and_put_back_when_removed():
    script = capture._init_script(".skeleton { display: none !important; }", [".skeleton"])
    # Applied at once on the root element, never deferred to DOMContentLoaded alone.
    assert "apply();" in script
    assert "document.head || root" in script
    # Put back whenever the page removes it or rewrites its head.
    assert "new MutationObserver" in script and "getElementById(id)" in script
    # Counts what the hide selectors match.
    assert "window.__xtmHidden" in script and '".skeleton"' in script
    assert capture.PAGE_STYLE_ID.startswith("__xtm")


def test_each_step_says_how_many_elements_it_found_hidden():
    assert capture.hidden_record({"hidden": 3, "first": 12_500.0}, 10.0) == {"count": 3, "first": 2.5}
    assert capture.hidden_record({"hidden": 0, "first": None}, 10.0) == {"count": 0, "first": None}
    assert capture.hidden_record(None, 10.0) is None
    events = [
        {"step": 1, "hidden": {"count": 0, "first": None}},
        {"step": 2, "hidden": {"count": 4, "first": 1.42}},
        {"step": 3},
    ]
    assert capture.hidden_words(events) == "hide: element(s) hidden 0 at step 1, 4 at step 2 (first matched at 1.42 s)"
    assert capture.hidden_words([{"step": 1}]) == ""
