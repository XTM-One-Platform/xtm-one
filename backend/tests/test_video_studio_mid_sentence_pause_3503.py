"""A pause inside a sentence of the narration (issue #3503).

A recording scene whose narration cues split one sentence into fragments on
different steps is laid with silence in the middle of the sentence: the
pre-render lint refuses it from the planned cue times, the render's audio
check from the words the voice was heard saying. A sentence on one cue, a
sentence break, and a list read with short beats after its commas pass.
"""

from __future__ import annotations

import time

from app.services.video_studio import audio_qc, pause_check, quality
from app.services.video_studio.narration_cues import PlacedCue
from app.services.video_studio.render_checks import BLOCKING_SEVERITIES, FAIL

FRAGMENTS = [
    ("Our inventory comes from", 0.0, 1.6),
    ("the tools that already know our estate,", 4.6, 7.0),
    ("and every change lands in minutes.", 7.2, 9.4),
]


def _placed(cues: list[tuple[str, float, float]]) -> list[PlacedCue]:
    return [PlacedCue(i, text, i, start, start, end) for i, (text, start, end) in enumerate(cues)]


def test_a_sentence_split_over_two_steps_is_refused_from_the_planned_cues():
    [pause] = pause_check.planned_pauses("profile", _placed(FRAGMENTS))
    assert (pause.before, pause.after) == ("from", "the")
    assert pause.boundary == "word"
    assert round(pause.seconds, 2) == 3.0
    message = pause.message("planned cue times")
    assert message.startswith("scene profile:")
    assert '"from" and "the"' in message
    assert "3.00 s" in message
    assert "tie the whole sentence to one step (its first)" in message
    assert "never reword" in message


def test_one_cue_per_sentence_passes():
    cues = [
        ("Our inventory comes from the tools that already know our estate.", 0.0, 4.0),
        ("Every change lands in minutes.", 9.0, 11.0),
    ]
    assert pause_check.planned_pauses("profile", _placed(cues)) == []


def test_a_beat_after_a_comma_passes_under_its_limit_and_not_over_it():
    short = [("First the assets,", 0.0, 1.2), ("then the owners.", 1.8, 2.8)]
    assert pause_check.planned_pauses("s", _placed(short)) == []
    long = [("First the assets,", 0.0, 1.2), ("then the owners.", 2.2, 3.2)]
    [pause] = pause_check.planned_pauses("s", _placed(long))
    assert pause.boundary == "clause"
    assert pause.allowed == pause_check.MAX_CLAUSE_PAUSE_SECONDS
    assert "after a comma" in pause.message("planned cue times")


def _heard(text: str, start: float, gaps: dict[int, float], word: float = 0.3, beat: float = 0.08):
    out, t = [], start
    for i, w in enumerate(text.split()):
        out.append(audio_qc.HeardWord(w.strip(".,").lower(), t, t + word))
        t += word + gaps.get(i, beat)
    return out


def test_the_voice_heard_stopping_inside_a_sentence_fails_the_audio_check():
    text = "Our inventory comes from the tools that already know our estate."
    heard = _heard(text, 10.0, {3: 2.5})
    narration = audio_qc.Narration("profile", text, 10.0, 20.0)
    [finding] = audio_qc.mid_sentence_pauses({"profile": heard}, [narration])
    assert finding.kind == pause_check.KIND
    assert finding.severity == FAIL
    assert finding.scene_id == "profile"
    assert finding.data["before"] == "from" and finding.data["after"] == "the"
    assert round(finding.data["seconds"], 2) == 2.5
    assert finding.fix == pause_check.FIX


def test_a_list_read_with_short_beats_and_a_sentence_break_pass_the_audio_check():
    text = "It reads endpoints, identities, clouds, and networks. Then it ranks them."
    # 0.3 s after each comma, 1.2 s between the two sentences.
    heard = _heard(text, 0.0, {2: 0.3, 3: 0.3, 4: 0.3, 6: 1.2})
    narration = audio_qc.Narration("list", text, 0.0, 10.0)
    assert audio_qc.mid_sentence_pauses({"list": heard}, [narration]) == []


def test_a_word_misheard_does_not_invent_a_pause():
    text = "Our inventory comes from the tools that already know our estate."
    heard = _heard(text, 0.0, {})
    heard[4] = audio_qc.HeardWord("da", heard[4].start, heard[4].end)
    narration = audio_qc.Narration("profile", text, 0.0, 10.0)
    assert audio_qc.mid_sentence_pauses({"profile": heard}, [narration]) == []


def test_the_check_runs_well_under_a_second_on_a_long_scene():
    text = " ".join(["one two three four five six seven, eight nine ten."] * 40)
    heard = _heard(text, 0.0, {})
    started = time.perf_counter()
    pause_check.heard_pauses("long", text, heard)
    assert time.perf_counter() - started < 1.0


def test_the_kind_is_a_blocking_quality_kind():
    assert pause_check.KIND in set(quality.FindingKind.__args__)  # type: ignore[attr-defined]
    assert quality.QUALITY_REPORT_VERSION >= 76
    assert "dense" in BLOCKING_SEVERITIES
