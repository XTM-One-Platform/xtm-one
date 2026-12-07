"""A long render's post-frame stages beat while they work and have their own bound (issue #3856).

A 26 min film (88 narrations, 1080p high) drew all its frames, then failed at 93 % "Mixing the sound": its sound mix,
its loudness pass over the whole premaster, its voice stem of 88 narrations and the mux each worked past the 120 s
stall window without telling the supervisor, which stopped the process, resumed it in place twice into the same
silent step, then failed the render.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools

import pytest

from app.services.video_studio import render

#: The wall time a test step may wait for its beats: never reached on a sane runner, a loaded xdist shard included.
BEATS_DEADLINE_SECONDS = 30.0
#: The film of the defect: 26 min, 88 narrations.
FILM_SECONDS = 26 * 60
NARRATIONS = 88


@pytest.mark.asyncio
async def test_a_long_mix_whose_passes_outlast_the_stall_window_keeps_beating(monkeypatch):
    # Scaled down: the stall window is 3 beats, and each of the mix's passes (88 clip loudness reads, the premaster,
    # the loudness pass, the encode) works past it without a frame of its own.
    monkeypatch.setattr(render, "POST_FRAME_BEAT_SECONDS", 0.01)
    stall_window = 0.03
    beats: list[float] = []
    loop = asyncio.get_running_loop()

    def beat() -> None:
        beats.append(loop.time())

    async def silent_pass() -> None:
        started = loop.time()
        while loop.time() - started < stall_window * 2:
            await asyncio.sleep(0.005)

    started = loop.time()
    async with render.working(beat, budget=BEATS_DEADLINE_SECONDS, step="Mixing the sound"):
        for _ in range(4):
            await silent_pass()
    assert beats, "the stage never told the supervisor it moved"
    # Never a gap in the beats as long as the stall window: the supervisor never takes the mix for a stall.
    marks = [started, *beats]
    assert max(b - a for a, b in itertools.pairwise(marks)) < stall_window * 2
    count = len(beats)
    await asyncio.sleep(0.05)
    assert len(beats) == count  # the beat ends with the stage


@pytest.mark.asyncio
async def test_a_hung_post_frame_step_ends_at_its_bound_and_is_retried(monkeypatch):
    monkeypatch.setattr(render, "POST_FRAME_BEAT_SECONDS", 0.01)
    with pytest.raises(render.PostFrameStalledError) as raised:
        async with render.working(lambda: None, budget=0.05, step="Mixing the sound"):
            await asyncio.sleep(5)
    assert "Mixing the sound" in str(raised.value)
    # Not a RuntimeError: a hung step is the platform's, so the render is retried, never failed for the project.
    assert not isinstance(raised.value, RuntimeError)


@pytest.mark.asyncio
async def test_a_steps_own_timeout_is_not_the_stage_bound():
    with pytest.raises(TimeoutError) as raised:
        async with render.working(lambda: None, budget=5.0, step="Mixing the sound"):
            raise TimeoutError("an ffmpeg pass ran past its own timeout")
    assert not isinstance(raised.value, render.PostFrameStalledError)


def test_the_bound_of_a_26_minute_film_covers_its_slowest_pass():
    budget = render.post_frame_budget(FILM_SECONDS)
    # Far past the 120 s stall window, and past the 1,800 s an ffmpeg pass may take by itself.
    assert budget >= 1800 + 120
    assert render.post_frame_budget(0) == render.POST_FRAME_FLOOR_SECONDS
    assert render.post_frame_budget(-5) == render.POST_FRAME_FLOOR_SECONDS
    assert NARRATIONS == 88  # the defect's film: each narration a clip loudness read in the mix


@pytest.mark.parametrize(
    ("stage", "step"),
    [
        ("audio", "Mixing the sound"),
        ("mux", "Joining the sound to the frames"),
        ("retake", "Mixing the sound again"),
        ("store", "Saving the video"),
    ],
)
def test_every_post_frame_stage_beats_under_its_bound(stage, step):
    source = inspect.getsource(render)
    opened = source.index(f'_stage(render_id, "{stage}", report, timings),')
    assert source.index(f'working(frame_done, budget=post_budget, step="{step}")', opened) - opened < 200


def test_a_hung_post_frame_stage_is_retried_not_failed():
    source = inspect.getsource(render)
    caught = source.index("except PostFrameStalledError as exc:")
    assert 'JobOutcome("retry"' in source[caught : caught + 300]
    # Caught before the RuntimeError branch that fails the render for the project.
    assert caught < source.index("    except RuntimeError as exc:\n        # A media problem")
