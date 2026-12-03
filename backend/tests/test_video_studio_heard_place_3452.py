"""The audio check keeps what it transcribed (#3452): a relaunch in the check transcribes only what it had not heard.

* each window transcribed is kept in the check's place after its narration, and stored beside the render;
* an attempt after reads back every window whose sound is the same, sends none of them again, and grades as the first;
* a window whose sound changed, or heard by another model, is transcribed again;
* a place of another version, or unreadable, is a check from the start.
"""

from __future__ import annotations

import asyncio
import json

import numpy as np

from app.services.video_studio import audio_qc
from tests.test_video_studio_audio_qc import SAID, _heard, _takes, _Transcriber


def _check(tmp_path, narrations, transcriber, place):
    return asyncio.run(
        audio_qc.check_audio(
            final_path="final.mp4",
            stem_path="stem.wav",
            narrations=narrations,
            transcriber=transcriber,
            unchecked_reason=None,
            scene_of=lambda at: None,
            workdir=str(tmp_path),
            known={},
            place=place,
        )
    )


def test_a_relaunched_audio_check_reads_back_every_window_it_transcribed_and_sends_none_again(monkeypatch, tmp_path):
    stored: list[str] = []

    async def store(path):
        stored.append(path.read_text(encoding="utf-8"))

    place = audio_qc.HeardPlace(tmp_path / "heard-place.json", store)
    narrations, _known = _takes(monkeypatch, tmp_path)
    first = _check(tmp_path, narrations, _Transcriber([_heard(SAID["s1"], 0.2), _heard(SAID["s2"], 0.2)]), place)
    assert first.summary["transcribed_parts"] == 2 and "taken_back_parts" not in first.summary
    # Kept and stored after each narration heard: a relaunch mid-check loses one narration at most.
    assert (
        len(stored) == 2 and len(json.loads(stored[0])["windows"]) == 1 and len(json.loads(stored[1])["windows"]) == 2
    )

    # The next attempt (another worker: the place taken back from the store) sends nothing and grades the same.
    again = _Transcriber([])
    second = _check(tmp_path, narrations, again, audio_qc.HeardPlace(tmp_path / "heard-place.json"))
    assert again.seconds == [] and second.summary["taken_back_parts"] == 2
    assert second.summary["wer"] == first.summary["wer"] and second.findings == first.findings


def test_a_window_whose_sound_or_model_changed_is_transcribed_again(monkeypatch, tmp_path):
    place = audio_qc.HeardPlace(tmp_path / "heard-place.json")
    narrations, _known = _takes(monkeypatch, tmp_path)
    _check(tmp_path, narrations, _Transcriber([_heard(SAID["s1"], 0.2), _heard(SAID["s2"], 0.2)]), place)

    # The second take heard altered (a retake, another stitch): that window alone is sent.
    def dropped(voice):
        voice[round(4.4 * audio_qc.ANALYSIS_RATE) : round(4.48 * audio_qc.ANALYSIS_RATE)] = 0.0
        return voice

    narrations, _known = _takes(monkeypatch, tmp_path, changed=dropped)
    one = _Transcriber([_heard(SAID["s2"], 0.2)])
    check = _check(tmp_path, narrations, one, place)
    assert len(one.seconds) == 1 and check.summary["taken_back_parts"] == 1

    # Another speech-to-text model: nothing it did not hear itself is read back.
    narrations, _known = _takes(monkeypatch, tmp_path)
    other = _Transcriber([_heard(SAID["s1"], 0.2), _heard(SAID["s2"], 0.2)])
    other.model = "other-stt"
    check = _check(tmp_path, narrations, other, place)
    assert len(other.seconds) == 2 and "taken_back_parts" not in check.summary


def test_a_place_of_another_version_or_unreadable_is_a_check_from_the_start(tmp_path):
    path = tmp_path / "heard-place.json"
    place = audio_qc.HeardPlace(path)
    assert place.load() == {}
    path.write_text("{not json", encoding="utf-8")
    assert place.load() == {}
    path.write_text(json.dumps({"version": audio_qc.HEARD_PLACE_VERSION + 1, "windows": {"k": {}}}), encoding="utf-8")
    assert place.load() == {}
    # A window kept whole reads back as it was heard.
    heard = audio_qc.HeardWindow(
        "s1", 0.3, 2.2, "en", (("every alert", (audio_qc.HeardWord("every", 0.3, 0.6),)),), "fake-stt"
    )
    assert place.save({"k": heard}) and place.load() == {"k": heard}


def test_the_window_key_is_the_sound_sent_its_place_and_its_model():
    narration = audio_qc.Narration("s1", "", 0.5, 2.0)
    voice = np.random.default_rng(1).standard_normal(3 * audio_qc.ANALYSIS_RATE).astype(np.float32) * 0.1
    key = audio_qc.window_key(voice, narration, (0.3, 2.2), "fake-stt")
    assert key == audio_qc.window_key(voice.copy(), narration, (0.3, 2.2), "fake-stt")
    assert key != audio_qc.window_key(voice, narration, (0.3, 2.3), "fake-stt")
    assert key != audio_qc.window_key(voice, narration, (0.3, 2.2), "other-stt")
    louder = voice.copy()
    louder[audio_qc.ANALYSIS_RATE] += 0.5
    assert key != audio_qc.window_key(louder, narration, (0.3, 2.2), "fake-stt")
    # Sound outside the narration's own span is silenced before it is sent: it never changes the key.
    outside = voice.copy()
    outside[round(0.35 * audio_qc.ANALYSIS_RATE)] += 0.5
    assert key == audio_qc.window_key(outside, narration, (0.3, 2.2), "fake-stt")
