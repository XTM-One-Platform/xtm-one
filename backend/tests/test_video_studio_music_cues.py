"""A score for a long video: several music cues across its scenes (``Music.cues``).

The spec form and its checks, the score each render places (each cue at its scene's start, the crossfades between),
the join of the cues' samples, the ranges each AI cue is composed for, and the single-source form left unchanged.
"""

import numpy as np
import pytest
from app.services.video_studio import music
from app.services.video_studio.spec import (Music, VideoSpecError,
                                            authored_spec, music_cue_ranges,
                                            parse_video_spec, referenced_ids)

TRACK_A = "00000000-0000-0000-0000-0000000000a1"
TRACK_B = "00000000-0000-0000-0000-0000000000a2"
FILE_ID = "00000000-0000-0000-0000-0000000000f1"


def _scenes(count: int) -> list[dict]:
    return [{"type": "title", "id": f"s{index + 1}", "title": f"Part {index + 1}"} for index in range(count)]


def _raw(cues: list[dict], count: int = 6, **music_fields) -> dict:
    return {"title": "T", "scenes": _scenes(count), "music": {"cues": cues, **music_fields}}


def test_the_single_source_form_is_unchanged() -> None:
    spec = parse_video_spec(authored_spec({"title": "T", "scenes": _scenes(1), "music": {"music_id": TRACK_A}}))
    assert spec.music.cues == []
    assert spec.music.scored is False
    assert spec.music.source == ("music", TRACK_A)
    assert music.ScoreBed.of(spec.music, 60.0, {"s1": 0.0}) is None
    assert music.Bed.of(spec.music, 60.0) is not None


def test_a_score_takes_cues_in_scene_order_one_per_scene() -> None:
    cues = [
        {"from_scene": "s1", "music_id": TRACK_A},
        {"from_scene": "s3", "prompt": "a darker pulse", "motif_music_id": TRACK_A},
        {"from_scene": "s5", "file_id": FILE_ID, "crossfade_s": 4},
    ]
    spec = parse_video_spec(authored_spec(_raw(cues)))
    assert spec.music.scored and spec.music.plays
    assert [cue.from_scene for cue in spec.music.cues] == ["s1", "s3", "s5"]
    refs = referenced_ids(authored_spec(_raw(cues)))
    assert refs["music"] == {TRACK_A} and refs["file"] == {FILE_ID}
    assert music_cue_ranges(spec) == (
        "cue 1 scenes s1 to s2: AI track `00000000-0000-0000-0000-0000000000a1`; "
        "cue 2 scenes s3 to s4: an AI track composed on save; cue 3 scenes s5 to s6: an uploaded sound"
    )


@pytest.mark.parametrize(
    ("raw", "words"),
    [
        (_raw([{"from_scene": "s9", "music_id": TRACK_A}]), "names no scene"),
        (_raw([{"from_scene": "s3", "music_id": TRACK_A}, {"from_scene": "s1", "music_id": TRACK_B}]), "order"),
        (_raw([{"from_scene": "s1", "music_id": TRACK_A}, {"from_scene": "s1", "music_id": TRACK_B}]), "same scene"),
        (_raw([{"from_scene": "s1"}]), "names no track"),
        (_raw([{"from_scene": "s1", "music_id": TRACK_A, "file_id": FILE_ID}]), "one source"),
        (_raw([{"from_scene": "s1", "music_id": TRACK_A}], music_id=TRACK_B), "either cues or one source"),
    ],
)
def test_a_score_that_cannot_play_is_refused(raw, words) -> None:
    with pytest.raises(VideoSpecError, match=words):
        authored_spec(raw)


def _three_cue_music(crossfade: float = 3.0) -> Music:
    return Music.model_validate(
        {
            "cues": [
                {"from_scene": "s1", "music_id": TRACK_A},
                {"from_scene": "s3", "music_id": TRACK_B, "crossfade_s": crossfade},
                {"from_scene": "s5", "file_id": FILE_ID, "crossfade_s": crossfade},
            ]
        }
    )


STARTS = {"s1": 0.0, "s2": 180.0, "s3": 312.4, "s4": 500.0, "s5": 731.25, "s6": 900.0}


def test_each_cue_starts_at_its_scene_and_crossfades_into_the_next() -> None:
    score = music.ScoreBed.of(_three_cue_music(), 1100.0, STARTS)
    assert score is not None and [cue.at for cue in score.cues] == [0.0, 312.4, 731.25]
    assert [cue.until for cue in score.cues] == [312.4, 731.25, 1100.0]
    assert [(cue.crossfade, cue.crossfade_out) for cue in score.cues] == [(0.0, 3.0), (3.0, 3.0), (3.0, 0.0)]
    # The fade in from silence on the first cue, the fade out at the video's end on the last alone.
    assert score.cues[0].fade_in > 0 and score.cues[0].fade_out == 0
    assert score.cues[2].fade_out > 0 and score.cues[1].fade_in == 0 == score.cues[1].fade_out
    assert "cue 2 312-731 s" in score.ranges_words()


def test_a_cue_not_composed_yet_leaves_the_one_before_playing_on() -> None:
    cues = Music.model_validate(
        {"cues": [{"from_scene": "s1", "music_id": TRACK_A}, {"from_scene": "s3", "prompt": "later"}]}
    )
    score = music.ScoreBed.of(cues, 600.0, STARTS)
    assert len(score.cues) == 1 and score.cues[0].until == 600.0


def test_a_crossfade_never_outlasts_a_cue_range() -> None:
    score = music.ScoreBed.of(_three_cue_music(crossfade=10.0), 740.0, STARTS)
    assert score.cues[1].crossfade_out == pytest.approx(740.0 - 731.25)


def test_the_joined_score_places_each_cue_on_its_sample_and_sums_to_level() -> None:
    rate = 1000
    score = music.ScoreBed.of(_three_cue_music(crossfade=2.0), 30.0, {"s1": 0.0, "s3": 10.0, "s5": 20.0})
    parts = [
        np.full((round(cue.length * rate), 2), float(index + 1), dtype=np.float32)
        for index, cue in enumerate(score.cues)
    ]
    joined = music.join_cues(score, parts, rate=rate)
    assert joined.shape == (30 * rate, 2)
    # Each cue is alone at full level away from its crossfades, starting on its scene's sample.
    assert joined[5 * rate, 0] == pytest.approx(1.0)
    assert joined[15 * rate, 0] == pytest.approx(2.0)
    assert joined[25 * rate, 0] == pytest.approx(3.0)
    # Within 50 ms of the scene the next cue is already heard (equal-power: sin/cos sum of squares is 1).
    assert joined[10 * rate + 50, 0] > 1.0
    gain_out = music.cue_envelope(score.cues[0], rate)
    gain_in = music.cue_envelope(score.cues[1], rate)
    tail = gain_out[-2 * rate :]
    head = gain_in[: 2 * rate]
    assert np.allclose(tail**2 + head**2, 1.0, atol=1e-6)


def test_the_chunked_join_matches_a_whole_length_envelope(monkeypatch) -> None:
    """Each cue is shaped and added a chunk at a time (the bed and one cue held, never a whole-length gain): the
    result is the one the whole envelope gives, a chunk edge inside a crossfade included."""
    monkeypatch.setattr(music, "_JOIN_CHUNK_FRAMES", 777)
    rate = 1000
    score = music.ScoreBed.of(_three_cue_music(crossfade=2.0), 30.0, {"s1": 0.0, "s3": 10.0, "s5": 20.0})
    rng = np.random.default_rng(7)
    parts = [rng.standard_normal((round(cue.length * rate), 2)).astype(np.float32) for cue in score.cues]
    expected = np.zeros((30 * rate, 2), dtype=np.float64)
    for cue, part in zip(score.cues, parts, strict=True):
        begin = round(cue.at * rate)
        gain = music.cue_envelope(cue, rate)
        count = min(len(part), len(gain), 30 * rate - begin)
        expected[begin : begin + count] += part[:count] * gain[:count, None]
    joined = music.join_cues(score, parts, rate=rate)
    assert joined.dtype == np.float32
    assert np.allclose(joined, expected, atol=1e-5)
    # A mono cue is spread over the bed's channels: the first cue mono, its left channel on both.
    mixed = [parts[0][:, :1], *parts[1:]]
    first = round(score.cues[0].length * rate)
    spread = music.join_cues(score, mixed, rate=rate)
    assert spread.shape == (30 * rate, 2)
    assert np.allclose(spread[:5000, 1], spread[:5000, 0])
    assert np.allclose(spread[:5000, 0], joined[:5000, 0], atol=1e-5) and first > 5000


def test_a_cue_gain_range_is_the_slice_of_its_envelope() -> None:
    rate = 1000
    score = music.ScoreBed.of(_three_cue_music(crossfade=2.0), 30.0, {"s1": 0.0, "s3": 10.0, "s5": 20.0})
    cue = score.cues[1]
    whole = music.cue_envelope(cue, rate)
    for start, stop in [(0, 500), (1500, 2600), (len(whole) - 2500, len(whole)), (0, len(whole) + 10)]:
        assert np.allclose(music._cue_gain(cue, rate, start, stop), whole[start:stop])


def test_a_score_digest_changes_with_its_cues_and_never_matches_a_single_bed() -> None:
    score = music.ScoreBed.of(_three_cue_music(), 1100.0, STARTS)
    moved = music.ScoreBed.of(_three_cue_music(), 1100.0, {**STARTS, "s3": 320.0})
    assert score.digest() != moved.digest()
    single = music.Bed.of(Music.model_validate({"music_id": TRACK_A}), 1100.0)
    assert score.digest() != single.digest()


def test_each_ai_cue_is_composed_for_its_range_and_the_next_crossfade() -> None:
    cues = [{"from_scene": "s1"}, {"from_scene": "s3"}, {"from_scene": "s5"}]
    spans = music.cue_ranges(cues, STARTS, 1100.0)
    assert spans == [(0.0, 312.4), (312.4, 731.25), (731.25, 1100.0)]
    assert music.cue_seconds(spans[1], 2.0) == pytest.approx(731.25 - 312.4 + 2.0)
    # Every range of a 1,100 s video fits one composition (generate_music composes at most 600 s).
    assert all(music.cue_seconds(span, 2.0) <= 600 for span in spans)


def test_the_render_records_each_cue_it_played() -> None:
    score = music.ScoreBed.of(_three_cue_music(), 1100.0, STARTS)
    record = music.score_record(score, ["file-a", "file-b", FILE_ID])
    assert record["kind"] == "score"
    assert [cue["at"] for cue in record["cues"]] == [0.0, 312.4, 731.25]
    assert record["cues"][0]["file_id"] == "file-a" and "file_id" not in record["cues"][2]


def test_a_refit_cue_changes_the_joined_bed_cache_key() -> None:
    score = music.ScoreBed.of(_three_cue_music(), 1100.0, STARTS)
    assert score is not None
    before = score.cache_key(["file-a", "file-b", FILE_ID])
    # A refit keeps the cue's music id (same digest) but composes a new file.
    assert score.cache_key(["file-a", "file-b2", FILE_ID]) != before
    assert score.cache_key(["file-a", "file-b", FILE_ID]) == before


class _Row:
    def __init__(self, file_id: str, status: str = "ready") -> None:
        self.file_id = file_id
        self.status = status


class _Db:
    def __init__(self, rows: dict[str, _Row]) -> None:
        self.rows = rows

    async def get(self, _model: object, key: object) -> object:
        return self.rows.get(str(key))


class _Render:
    def __init__(self, record: dict[str, object]) -> None:
        self.id = "r1"
        self.music = record


@pytest.mark.asyncio
async def test_a_render_that_played_the_score_is_described_as_playing_it() -> None:
    from app.models.video_studio import JOB_READY

    cues = _three_cue_music()
    score = music.ScoreBed.of(cues, 1100.0, STARTS)
    assert score is not None
    render = _Render(music.score_record(score, ["file-a", "file-b", FILE_ID]))
    db = _Db({TRACK_A: _Row("file-a", JOB_READY), TRACK_B: _Row("file-b", JOB_READY)})
    note = await music.render_music_note(db, render, cues)
    assert note is not None and "no music" not in note and "the score the video plays now" in note
    # Cue 2 composed again since the render: told apart by the file it played.
    db.rows[TRACK_B] = _Row("file-b2", JOB_READY)
    note = await music.render_music_note(db, render, cues)
    assert note is not None and "earlier take of cue 2" in note
