"""Issue #3533, H8: a short cue read at the voice's own rate at speed 1.0 is not a pace finding.

On film 83ecc30d the mix check warned ``pace_fast`` on single cues of 6 to 11 words read at 190 to 298 words a minute
at voice speed 1.0: the engine's natural rate on a short clause, its words a minute swinging with a second of voice,
and the only fix it named (slow the voice) is not one. At speed 1.0 or under a fast pace is now judged over the whole
narration, and only from ``PACE_FAST_MIN_SECONDS`` voiced seconds on; over speed 1.0 each cue is judged as before.
"""

from __future__ import annotations

from app.services.video_studio import mix_check


def _blocks(seconds: float) -> list[tuple[float, float]]:
    return [(round(0.4 + k * 0.1, 3), -16.0) for k in range(round((seconds - 0.4) / 0.1) + 1)]


def _cued(speed: float, cues: list[tuple[int, float, float]]) -> mix_check.ScenePace:
    """A scene said in cues ``(words, start, seconds)``."""
    paced = tuple(mix_check.CuePace(k + 1, w, s, (a, a + s)) for k, (w, a, s) in enumerate(cues))
    words = sum(c.words for c in paced)
    seconds = round(sum(c.seconds for c in paced), 2)
    return mix_check.ScenePace("rec", words, seconds, speed, (cues[0][1], cues[-1][1] + cues[-1][2]), paced)


def _codes(pace: mix_check.ScenePace) -> list[str]:
    report = mix_check.analyse(_blocks(40.0), duration=40.0, scenes=[("rec", 0.0, 40.0)], paces=[pace])
    return [p.code for p in report.problems if p.code.startswith("pace_")]


def test_short_fast_cues_at_speed_one_are_not_a_finding():
    # 11 words in 3.5 s (189 wpm), 11 in 3.6 s (183), 7 in 2.0 s (210): the voice's own pace on short cues.
    pace = _cued(1.0, [(11, 1.0, 3.5), (11, 10.0, 3.6), (7, 20.0, 2.0)])
    assert all(c.wpm > mix_check.FAST_WPM for c in pace.cues)
    # Summed, the cues read 29 words in 9.1 s (191 wpm) over the length floor: they are never summed into a finding.
    assert pace.wpm > mix_check.FAST_WPM and pace.seconds >= mix_check.PACE_FAST_MIN_SECONDS
    assert _codes(pace) == []


def test_a_single_short_narration_at_speed_one_is_not_read_fast():
    pace = mix_check.ScenePace("rec", 6, 1.84, 1.0, (1.0, 2.84))  # 196 wpm
    assert pace.wpm > mix_check.FAST_WPM and _codes(pace) == []


def test_a_long_narration_read_fast_at_speed_one_still_warns_on_the_whole():
    pace = mix_check.ScenePace("rec", 32, 9.6, 1.0, (1.0, 10.6))  # 32 words in 9.6 s: 200 wpm
    report = mix_check.analyse(_blocks(40.0), duration=40.0, scenes=[("rec", 0.0, 40.0)], paces=[pace])
    [fast] = [p for p in report.problems if p.code == "pace_fast"]
    assert fast.message.startswith("the narration is read at 200 words a minute (32 words in 9.6 s at speed 1)")


def test_a_long_fast_cue_at_speed_one_still_warns_and_names_the_cue():
    pace = _cued(1.0, [(10, 1.0, 4.0), (32, 10.0, 9.6)])  # cue 2: 32 words in 9.6 s, 200 wpm
    report = mix_check.analyse(_blocks(40.0), duration=40.0, scenes=[("rec", 0.0, 40.0)], paces=[pace])
    [fast] = [p for p in report.problems if p.code == "pace_fast"]
    assert fast.message.startswith("cue 2 of the narration is read at 200 words a minute (32 words in 9.6 s")


def test_over_speed_one_a_fast_cue_still_warns_and_names_the_cue():
    pace = _cued(1.25, [(10, 1.0, 4.0), (10, 10.0, 2.5)])  # cue 2: 240 wpm
    report = mix_check.analyse(_blocks(40.0), duration=40.0, scenes=[("rec", 0.0, 40.0)], paces=[pace])
    [fast] = [p for p in report.problems if p.code == "pace_fast"]
    assert fast.message.startswith("cue 2 of the narration is read at 240 words a minute")
    assert "lower its speed" in fast.message


def test_a_slow_cue_at_speed_one_still_warns():
    pace = _cued(1.0, [(10, 1.0, 3.6), (10, 10.0, 7.0)])  # cue 2: 86 wpm
    assert _codes(pace) == ["pace_slow"]
