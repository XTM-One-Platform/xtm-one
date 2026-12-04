"""Issue #3533 (H7): a recording that ends before its narration says which cue overruns which last step, by how much."""

from types import SimpleNamespace
from typing import Any

from app.services.video_studio import quality
from app.services.video_studio.narration_cues import PlacedCue, StepWindow

TAKE = "take-1"


def _scene(**extra: Any) -> SimpleNamespace:
    base = {
        "id": "r",
        "type": "recording",
        "take_id": TAKE,
        "fit": "none",
        "speed": 1.0,
        "hold_end": 0.0,
        "extend_mode": "zoom",
    }
    return SimpleNamespace(**{**base, **extra})


# A scene starting at 10 s of the video: its footage plays 12 s, then its last frame holds 4 s (to 26 s).
_PLANNED = {
    "id": "r",
    "type": "recording",
    "start": 10.0,
    "end": 26.0,
    "time_map": [[0.0, 0.0], [12.0, 12.0], [16.0, 12.0]],
}
_STEPS = [
    StepWindow(1, "click", "Open the settings", 10.5, 15.0),
    StepWindow(2, "click", "Save changes", 15.0, 22.0),
]


def _facts(cues: list[PlacedCue]) -> quality.ContentFacts:
    return quality.ContentFacts(ready_takes={TAKE}, steps={"r": _STEPS}, cued={"r": cues})


def test_the_overrunning_cue_its_last_step_and_its_seconds_are_named() -> None:
    cues = [
        PlacedCue(0, "Open the settings page.", 1, 10.5, 10.5, 14.0),
        PlacedCue(1, "Save the changes and watch the result arrive.", 2, 15.0, 15.0, 25.0, tail=0.4),
    ]
    words = quality._held_frame(_scene(), _PLANNED, _facts(cues), 4.0)
    assert words is not None and words.startswith("its recording ends about 4.0 s before its narration does")
    # The voice stops at 24.6 s (25.0 minus its kept silence); the footage ends at 22.0 s.
    assert 'Where: narration cue 2 ("Save the changes and watch the result arrive.", tied to step 2)' in words
    assert 'is still said 2.6 s after the footage ends on its last step, step 2 ("Save changes")' in words
    assert "record a step after step 2" in words


def test_the_seconds_are_the_named_cues_own_when_two_cues_overrun() -> None:
    cues = [
        PlacedCue(0, "Save the changes.", 2, 15.0, 15.0, 23.0),
        PlacedCue(1, "Then watch the result arrive.", 2, 23.0, 23.0, 25.5),
    ]
    words = quality._held_frame(_scene(), _PLANNED, _facts(cues), 4.0)
    # Cue 1 stops at 23.0 s, 1.0 s past the footage's end at 22.0 s; cue 2's later end is not its seconds.
    assert words is not None and 'Where: narration cue 1 ("Save the changes.", tied to step 2)' in words
    assert "is still said 1.0 s after the footage ends" in words


def test_a_cue_said_before_the_footage_ends_is_not_named() -> None:
    cues = [PlacedCue(0, "Open the settings page.", 1, 10.5, 10.5, 21.9)]
    words = quality._held_frame(_scene(), _PLANNED, _facts(cues), 4.0)
    assert words is not None and "Where:" not in words


def test_a_scene_not_said_in_cues_keeps_the_plain_words() -> None:
    words = quality._held_frame(_scene(), _PLANNED, quality.ContentFacts(ready_takes={TAKE}), 4.0)
    assert words is not None and "Where:" not in words and "record more of the flow" in words


def test_the_fit_auto_words_carry_the_place_too() -> None:
    cues = [PlacedCue(0, "Untied words go on and on.", None, None, 18.0, 24.0)]
    words = quality._held_frame(_scene(fit="auto", speed=0.5), _PLANNED, _facts(cues), 4.0)
    assert words is not None and 'Where: narration cue 1 ("Untied words go on and on.")' in words
    assert "is still said 2.0 s after the footage ends" in words
