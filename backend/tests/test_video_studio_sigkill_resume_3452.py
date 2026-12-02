"""A render whose worker is SIGKILLed - no hand-back, no ``finally`` - resumes from what it stored (issue #3452).

A deploy that outlasts the grace period, a node lost, an out-of-memory kill: the worker never hands the render back
and its disk goes with it. The next attempt runs on another worker, in another working directory, and must go on from
what the killed one stored beside the render, never from frame 0:

* killed at about 50 % and at about 95 % of its frames, the render draws again at most the segment that was open
  (a segment holds at most ``SEGMENT_SECONDS`` of frames, the 30 s bound of the issue), and its video has the same
  frames, decoded, as an uninterrupted render of the same document;
* killed in the middle of the duplicate logo pass, the next pass reads only the samples not judged and makes the
  same finding as an uninterrupted pass.

Each attempt is a real process killed with SIGKILL; the object store is a directory the processes share
(``video_studio_dir_store``). The frame tests need Chromium and ffmpeg (the Browser tool job runs them).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.services.video_studio import compositor, encoder

BACKEND = Path(__file__).resolve().parents[1]
CHILD = BACKEND / "tests" / "video_studio_sigkill_child.py"
RENDER_ID = "00000000-0000-4000-8000-000000003452"

posix = pytest.mark.skipif(os.name != "posix", reason="SIGKILL and process groups")


def _attempt(mode: str, store: Path, workdir: Path, kill_at: int) -> tuple[int, str]:
    """One attempt in a process group of its own; its exit code (``-9`` when killed) and what it printed."""
    ran = subprocess.run(  # noqa: S603
        [sys.executable, str(CHILD), mode, str(store), str(workdir), RENDER_ID, str(kill_at)],
        capture_output=True,
        text=True,
        timeout=600,
        cwd=str(BACKEND),
        env={**os.environ, "PYTHONPATH": str(BACKEND)},
        start_new_session=True,
    )
    if ran.returncode not in (0, -9):
        text = ran.stderr
        if "Executable doesn't exist" in text or "playwright install" in text.lower():
            if os.environ.get("REQUIRE_CHROMIUM") == "1":
                pytest.fail(f"Playwright's Chromium is required here and is not installed: {text[-500:]}")
            pytest.skip("Playwright's Chromium is not installed (python -m playwright install chromium)")
        raise AssertionError(f"attempt exited {ran.returncode}: {text[-3000:]}")
    return ran.returncode, ran.stdout


def _frames_drawn(out: str) -> int:
    return len(re.findall(r"^frame \d+$", out, flags=re.M))


def _video(out: str) -> str:
    return str(re.findall(r"^video (.+)$", out, flags=re.M)[-1])


def _md5s(video: str) -> list[str]:
    from tests.test_video_studio_render_pages import _frames

    return _frames(video)


@posix
@pytest.mark.chromium
@pytest.mark.parametrize("share", [0.5, 0.95])
def test_a_render_sigkilled_mid_draw_resumes_on_another_worker_from_what_it_stored(
    tmp_path: Path, share: float
) -> None:
    if not encoder.encoder_available():
        pytest.skip("ffmpeg is not installed")
    from tests.test_video_studio_render_stall import _document

    total = int(_document()["frames"])
    fps = int(_document()["fps"])
    # Uninterrupted, on its own: the frames every resumed render must play.
    code, out = _attempt("frames", tmp_path / "store-whole", tmp_path / "whole", 0)
    assert code == 0 and _frames_drawn(out) == total
    expected = _md5s(_video(out))
    assert len(expected) == total

    store = tmp_path / "store"
    kill_at = max(1, round(total * share))
    code, out = _attempt("frames", store, tmp_path / "worker-a", kill_at)
    assert code == -9, "the first attempt is killed, never handed back"
    assert _frames_drawn(out) == kill_at
    segment = compositor.segment_frames(total, fps)
    stored = sorted(
        name for name in os.listdir(store / "video-studio/render-segments" / RENDER_ID) if name != "_checks"
    )
    assert stored, "the segments it closed were stored before the kill"

    # Another worker: another working directory; the first one's disk is gone with it.
    shutil.rmtree(tmp_path / "worker-a")
    code, out = _attempt("frames", store, tmp_path / "worker-b", 0)
    assert code == 0
    drawn_again = _frames_drawn(out)
    lost = drawn_again - (total - kill_at)
    # Lost: the segment open at the kill, and at most the one closed just before it whose upload the kill may have
    # cut. Two segments of SEGMENT_SECONDS: under the issue's 30 s of work at the default segment length.
    assert 0 <= lost <= 2 * segment, f"resumed from frame {total - drawn_again}, killed at {kill_at}"
    assert drawn_again < total, "never from frame 0"
    assert 2 * compositor.SEGMENT_SECONDS <= 30
    resumed = _md5s(_video(out))
    assert len(resumed) == total == (_probe_frames(_video(out)))
    # The frames kept from the killed attempt are its own, decoded, and so are the frames drawn after the segment it
    # resumed at. That one segment starts a page of its own, as a chunk does, so its frames are drawn again from the
    # page's warm-up rather than bytes for bytes: the convention of test_video_studio_render_pages, its count checked.
    resumed_at = total - drawn_again
    after = min(total, resumed_at + segment)
    assert resumed[:resumed_at] == expected[:resumed_at], "the frames kept are the killed attempt's own"
    assert resumed[after:] == expected[after:], "the frames after the segment drawn again are an uninterrupted render's"


def _probe_frames(video: str) -> int:
    import asyncio

    return asyncio.run(encoder.probe(video)).frame_count


def _asked(out: str) -> list[int]:
    return [int(number) for number in re.findall(r"^asked (\d+)$", out, flags=re.M)]


def _found(out: str) -> list[str]:
    return re.findall(r"^found (.+)$", out, flags=re.M)


@posix
def test_a_render_sigkilled_mid_duplicate_logo_check_goes_on_from_the_sample_it_reached(tmp_path: Path) -> None:
    code, whole = _attempt("logos", tmp_path / "store-whole", tmp_path / "whole", 0)
    assert code == 0
    every = sorted(_asked(whole))
    assert len(every) > 1 and _found(whole)

    store = tmp_path / "store"
    # Killed right after its second place is stored: the second sample is judged, the third is not.
    code, _out = _attempt("logos", store, tmp_path / "worker-a", 2)
    assert code == -9, "killed in the middle of the pass, never handed back"
    place = store / "video-studio/render-segments" / RENDER_ID / "_checks" / "duplicate-logo-place.json"
    assert place.is_file(), "the pass's place is stored beside the render before the kill"

    shutil.rmtree(tmp_path / "worker-a")
    code, again = _attempt("logos", store, tmp_path / "worker-b", 0)
    assert code == 0
    asked_again = _asked(again)
    # Only the samples not judged before the kill, and the frame of a finding whose proof went with the first
    # worker's disk (drawn again, not judged again): never the whole pass.
    assert asked_again and set(asked_again) <= set(every)
    assert every[1] not in asked_again, "a sample judged before the kill is not read again"
    assert every[-1] in asked_again, "the sample not judged is read"
    assert _found(again) == _found(whole), "the same finding as an uninterrupted pass"
