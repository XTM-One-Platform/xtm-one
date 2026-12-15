"""The narration reaches the video, spoken by the platform's speech model, and is heard in the editor.

- A render runs in a process of its own and an AI track in the worker: neither
  has a request's caller nor a service identity, so each is made as the person
  who asked for it - without it the Filigran AI Gateway cannot sign the speech
  request and every narration failed while the render still finished, silent.
- A video narrates with the model it names among those allowed, else the
  platform's, followed at each render without any re-render (#3006); a model
  not allowed and a voice the speaking model lacks are refused at save, a
  stored voice of another model is spoken by its counterpart, and
  ``voice.describe`` (the ``Voice-over:`` line) says the model and the voice,
  or why nothing speaks.
- The editor's preview speaks from the render's own voice cache: a spoken
  narration plays at its measured length, a manager's draft has its missing
  narrations spoken in the background, once per narration.
"""

import asyncio
import hashlib
import struct
import uuid
import wave
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.llm import identity
from app.models.user import User
from app.models.video_studio import (JOB_FAILED, JOB_PENDING, VideoMusic,
                                     VideoProject, VideoRender)
from app.services.video_studio import (jobs, lexicon_store, music, projects,
                                       render, runners, voice)
from app.services.video_studio.spec import (SpecProblem, VideoSpecError,
                                            parse_video_spec)

PLATFORM_ID = uuid.uuid4()
OTHER_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def no_service_identity(monkeypatch):
    """A render's process and the worker have none: the job alone says whom a call is for."""
    monkeypatch.setattr(identity, "_service_identity", None)


def _maker() -> User:
    return User(id=uuid.uuid4(), email="maker@example.com", is_active=True)


# ── The jobs act for their person ─────────────────────────────────────────


def test_a_render_speaks_as_the_person_who_asked_for_it(monkeypatch):
    maker = _maker()
    row = VideoRender(id=uuid.uuid4(), project_id=uuid.uuid4(), user_id=maker.id, status=JOB_PENDING, quality="high")
    project = VideoProject(id=row.project_id, title="Demo", spec={}, revision=1)
    rows = {VideoRender: row, VideoProject: project, User: maker}
    seen: list[identity.LLMCallerIdentity] = []

    class _Db:
        async def get(self, model, _key, **_options):
            return rows.get(model)

        async def commit(self):
            return None

    @asynccontextmanager
    async def session():
        yield _Db()

    async def effective_spec(_db, _project, _user):
        # Read before the media and the voice-over: every provider call after it is signed as the requester.
        seen.append(identity.resolve_llm_caller())
        raise VideoSpecError([SpecProblem("scenes", "stops the render here")])

    monkeypatch.setattr(render, "async_session", session)
    monkeypatch.setattr(projects, "effective_spec", effective_spec)
    assert asyncio.run(render.run_render(str(row.id))).kind == "done"
    assert seen == [identity.LLMCallerIdentity(user_id=maker.id, email="maker@example.com")]
    assert row.status == JOB_FAILED


def test_an_ai_track_is_composed_as_the_person_it_is_made_for(monkeypatch):
    maker = _maker()
    row = VideoMusic(
        id=uuid.uuid4(),
        user_id=maker.id,
        provider="elevenlabs",
        model="music_v2",
        prompt="A calm synth bed",
        params={"duration_seconds": 30},
        status=JOB_PENDING,
    )
    seen: list[identity.LLMCallerIdentity] = []
    marks: list[dict] = []

    class _Db:
        async def get(self, model, _key):
            return maker if model is User else row

        async def commit(self):
            return None

    @asynccontextmanager
    async def session():
        yield _Db()

    async def resolve(_db, _user_id, *, model=None, provider_id=None, **_kwargs):
        return object(), model, SimpleNamespace(id=provider_id, provider="elevenlabs")

    async def generate(_provider, _request):
        seen.append(identity.resolve_llm_caller())
        raise music.MusicError("refused")

    async def mark(_kind, _job_id, **changes):
        marks.append(changes)

    monkeypatch.setattr(runners, "async_session", session)
    monkeypatch.setattr(music, "resolve", resolve)
    monkeypatch.setattr(music, "generate", generate)
    monkeypatch.setattr(jobs, "mark", mark)
    assert asyncio.run(runners.run_music(str(row.id))).kind == "done"
    assert seen == [identity.LLMCallerIdentity(user_id=maker.id, email="maker@example.com")]
    assert marks[-1]["status"] == JOB_FAILED


# ── What will speak the narration: the model the video names, else the platform's (#3006) ──


def _target(config_id, model: str, label: str, voice_id: str | None = None, voices: tuple[str, ...] = ()):
    listed = [SimpleNamespace(id=f"v-{name.lower()}", name=name) for name in voices]

    class _Provider:
        async def list_voices(self, _model):
            return listed

        def speech_takes_style(self, _model):
            return False

    from app.llm.router import SpeechTarget

    return SpeechTarget(
        provider=_Provider(),
        model=model,
        config=SimpleNamespace(id=config_id, provider="elevenlabs", display_name=label),
        voice=voice_id,
    )


ELEVEN_VOICES = ("Brian", "Eric", "George", "Sarah", "Rachel")
PLATFORM = _target(PLATFORM_ID, "eleven_v4", "ElevenLabs", "v-rachel", ELEVEN_VOICES)
OPENAI = _target(OTHER_ID, "gpt-4o-mini-tts", "OpenAI", "marin", ("marin", "onyx", "nova"))


def _platform(monkeypatch, target=PLATFORM, seen: list | None = None):
    async def get_speech_provider(_db, **kwargs):
        if seen is not None:
            seen.append(kwargs)
        if target is None:
            raise ValueError("No speech model is available to you.")
        return target

    monkeypatch.setattr("app.llm.router.get_speech_provider", get_speech_provider)


def _spec(voiceover: dict | None = None, narration: str | None = "Every alert, in context.") -> object:
    scene = {"id": "s1", "type": "title", "title": "Hello", **({"narration": narration} if narration else {})}
    return parse_video_spec({"title": "Demo", "scenes": [scene], **({"voiceover": voiceover} if voiceover else {})})


def test_a_pinned_allowed_speech_model_is_honoured_at_render(monkeypatch):
    seen: list = []
    _platform(monkeypatch, OPENAI, seen=seen)
    pinned = _spec({"provider_id": str(OTHER_ID), "model": "gpt-4o-mini-tts", "voice": "onyx"})
    target = asyncio.run(voice.resolve(object(), uuid.uuid4(), pinned.voiceover))
    assert target.model == "gpt-4o-mini-tts"
    # The model the video names reaches the router, as an agent's own model does.
    assert seen == [{"user_id": seen[0]["user_id"], "provider_id": str(OTHER_ID), "model": "gpt-4o-mini-tts"}]


def test_a_video_naming_no_model_follows_the_default_and_its_change(monkeypatch):
    seen: list = []
    spec = _spec({"voice": "marin"})
    _platform(monkeypatch, OPENAI, seen=seen)
    assert asyncio.run(voice.resolve(object(), uuid.uuid4(), spec.voiceover)).model == "gpt-4o-mini-tts"
    assert seen[0]["provider_id"] is None and seen[0]["model"] is None
    _platform(monkeypatch, PLATFORM)
    assert asyncio.run(voice.resolve(object(), uuid.uuid4(), spec.voiceover)).model == "eleven_v4"


def test_a_change_of_the_default_flags_no_render_and_renders_nothing():
    # A render made stays as it is (#3006): no stale-render line, no narrated-on note to compare.
    assert not hasattr(voice, "stale_render_line") and not hasattr(voice, "narrated_note")
    assert "narrated_note" not in Path(render.__file__).read_text()


def test_no_migration_strips_the_stored_speech_models():
    versions = Path(__file__).resolve().parents[1] / "alembic/versions"
    assert not list(versions.glob("v3006*"))


@pytest.mark.parametrize(("foreign", "counterpart"), [("onyx", "v-brian"), ("echo", "v-eric"), ("nova", "v-sarah")])
def test_a_stored_foreign_voice_is_spoken_by_its_counterpart(monkeypatch, foreign, counterpart):
    _platform(monkeypatch)
    spec = _spec({"voice": foreign})
    target = asyncio.run(voice.resolve(object(), uuid.uuid4(), spec.voiceover))
    assert target.replaces == (foreign, counterpart)
    assert voice.spoken_voice(target, foreign) == counterpart
    line = asyncio.run(voice.describe(object(), uuid.uuid4(), spec))
    assert f"voice {counterpart}" in line and f"Its voice {foreign} is not one of eleven_v4" in line


def test_a_voice_of_the_model_speaks_as_written(monkeypatch):
    _platform(monkeypatch)
    target = asyncio.run(voice.resolve(object(), uuid.uuid4(), _spec({"voice": "George"}).voiceover))
    assert target.replaces is None and voice.spoken_voice(target, "George") == "George"


def test_the_voice_over_line_says_whose_model_speaks(monkeypatch):
    _platform(monkeypatch)
    line = asyncio.run(voice.describe(object(), uuid.uuid4(), _spec()))
    assert line.startswith("Voice-over: eleven_v4 on ElevenLabs (the platform's speech model, Settings > AI and models")
    assert line.endswith(", voice v-rachel.")
    _platform(monkeypatch, OPENAI)
    pinned = asyncio.run(voice.describe(object(), uuid.uuid4(), _spec({"model": "gpt-4o-mini-tts"})))
    assert pinned.startswith("Voice-over: gpt-4o-mini-tts on OpenAI (named by the video)")


def test_a_narration_nothing_can_speak_says_why_before_the_render(monkeypatch):
    _platform(monkeypatch, None)
    line = asyncio.run(voice.describe(object(), uuid.uuid4(), _spec()))
    assert line == "Voice-over: No speech model is available to you. The narration is shown as captions."


def test_no_voice_over_line_without_a_narration_to_speak(monkeypatch):
    _platform(monkeypatch)
    assert asyncio.run(voice.describe(object(), uuid.uuid4(), _spec(narration=None))) == ""
    assert asyncio.run(voice.describe(object(), uuid.uuid4(), _spec({"enabled": False}))) == ""


# ── The save checks the model named and the voice against the model that speaks ──

ALLOWED = [
    {"model": "eleven_v4", "provider": "elevenlabs", "provider_id": str(PLATFORM_ID), "label": "ElevenLabs"},
    {"model": "gpt-4o-mini-tts", "provider": "openai", "provider_id": str(OTHER_ID), "label": "OpenAI"},
]


def _check(monkeypatch, voiceover: dict, previous: dict | None = None):
    targets = {str(PLATFORM_ID): PLATFORM, str(OTHER_ID): OPENAI}

    async def get_speech_provider(_db, *, user_id=None, provider_id=None, model=None):
        if provider_id is None:
            return PLATFORM
        if str(provider_id) not in targets:
            raise ValueError("No speech provider with this id is configured.")
        from dataclasses import replace

        return replace(targets[str(provider_id)], model=model or targets[str(provider_id)].model)

    async def list_speech_models_for(_db, *, user_id):
        return ALLOWED

    monkeypatch.setattr("app.llm.router.get_speech_provider", get_speech_provider)
    monkeypatch.setattr("app.llm.router.list_speech_models_for", list_speech_models_for)
    authored = {"title": "Demo", "scenes": [], "voiceover": voiceover}
    return asyncio.run(voice.check_voiceover(object(), uuid.uuid4(), authored, previous=previous))


def test_a_save_keeps_an_allowed_speech_model_with_one_of_its_voices(monkeypatch):
    pinned = {"provider_id": str(OTHER_ID), "model": "gpt-4o-mini-tts", "voice": "onyx"}
    saved, notes = _check(monkeypatch, pinned)
    assert saved["voiceover"] == pinned and notes == []


def test_a_save_refuses_a_speech_model_not_allowed_naming_the_allowed_ones(monkeypatch):
    with pytest.raises(VideoSpecError) as unknown_provider:
        _check(monkeypatch, {"provider_id": str(uuid.uuid4()), "model": "gpt-4o-mini-tts"})
    [problem] = unknown_provider.value.problems
    assert problem.path == "voiceover.model"
    assert "gpt-4o-mini-tts cannot speak this video: No speech provider with this id is configured." in problem.message
    assert "eleven_v4 on ElevenLabs" in problem.message and "gpt-4o-mini-tts on OpenAI" in problem.message
    with pytest.raises(VideoSpecError) as unknown_model:
        _check(monkeypatch, {"provider_id": str(OTHER_ID), "model": "tts-9"})
    assert "tts-9 is not a speech model of OpenAI" in unknown_model.value.problems[0].message


def test_a_stored_model_no_longer_allowed_is_kept_on_an_edit(monkeypatch):
    stored = {"voiceover": {"provider_id": str(uuid.uuid4()), "model": "gone-tts", "voice": "Old"}}
    saved, _notes = _check(monkeypatch, dict(stored["voiceover"], speed=1.1), previous=stored)
    assert saved["voiceover"]["model"] == "gone-tts" and saved["voiceover"]["speed"] == 1.1


def test_a_save_maps_a_foreign_voice_and_refuses_an_unknown_one(monkeypatch):
    saved, notes = _check(monkeypatch, {"voice": "fable"})
    assert saved["voiceover"] == {"voice": "George"}
    assert notes == [
        "voiceover.voice fable is not a voice of eleven_v4: replaced by George, its counterpart (same gender and register)."
    ]
    with pytest.raises(VideoSpecError) as refused:
        _check(monkeypatch, {"voice": "Zelda"})
    assert refused.value.problems[0].path == "voiceover.voice"
    assert "Its voices: Brian, Eric, George, Sarah, Rachel." in refused.value.problems[0].message
    # The voice is checked against the model the video names, not the default.
    with pytest.raises(VideoSpecError) as foreign:
        _check(monkeypatch, {"provider_id": str(OTHER_ID), "model": "gpt-4o-mini-tts", "voice": "Brian"})
    assert "Brian is not a voice of gpt-4o-mini-tts" in foreign.value.problems[0].message


# ── A preview speaks with the model named, else the platform's ───────────


def _preview_voiceover(monkeypatch, arguments: dict):
    from app.services.builtin_tools import video_studio as tool
    from app.services.video_studio import assets, encoder
    from app.tools.base import ToolCall

    maker = _maker()

    @asynccontextmanager
    async def session():
        yield object()

    async def find_user(_db, _user_id):
        return maker

    async def resolve(_db, _user_id, _wanted):
        return PLATFORM

    async def synthesize(target, *, voice=None, out_path, **_kwargs):
        Path(out_path).write_bytes(b"RIFF")
        return voice or target.voice or "", []

    async def probe(_path):
        return SimpleNamespace(duration=2.4)

    async def store_path(_path, **_kwargs):
        return SimpleNamespace(
            id=uuid.uuid4(), filename="voiceover-preview.wav", content_type="audio/wav", size=4, s3_object_name="v.wav"
        )

    monkeypatch.setattr(tool, "async_session", session)
    monkeypatch.setattr(tool, "_user", find_user)
    monkeypatch.setattr(voice, "resolve", resolve)
    monkeypatch.setattr(voice, "synthesize", synthesize)
    monkeypatch.setattr(encoder, "probe", probe)
    monkeypatch.setattr(assets, "store_path", store_path)
    _definitions, executor = tool.build_video_studio_tools(None, str(maker.id))
    return asyncio.run(
        executor.execute_tool(ToolCall(id="c1", name="preview_voiceover", arguments={"text": "Hello.", **arguments}))
    )


def test_a_preview_on_the_platform_s_model_puts_only_the_voice_into_the_video(monkeypatch):
    result = _preview_voiceover(monkeypatch, {"voice": "Brian"})
    assert not result.is_error, result.content
    assert 'set its voiceover {"voice": "Brian"}' in result.content
    assert "the video follows the platform's speech model" in result.content
    assert str(PLATFORM_ID) not in result.content


def test_a_preview_on_a_named_speech_model_puts_that_model_into_the_video(monkeypatch):
    # provider_id and model stay optional: named, they are heard and carried into the video (#3006).
    result = _preview_voiceover(monkeypatch, {"provider_id": str(PLATFORM_ID), "model": "eleven_v4", "voice": "Brian"})
    assert not result.is_error, result.content
    assert f'"provider_id": "{PLATFORM_ID}", "model": "eleven_v4", "voice": "Brian"' in result.content


# ── The editor hears the narration ────────────────────────────────


def _digest(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def _wav_head(seconds: float, *, rate: int = 48000, channels: int = 2) -> bytes:
    """The first bytes of a WAV as ffmpeg writes ``pcm_f32le``: an IEEE float ``fmt ``, ``fact``, ``LIST``, then ``data``."""
    frames = int(seconds * rate)
    block = channels * 4
    fmt = struct.pack("<HHIIHHH", 3, channels, rate, rate * block, block, 32, 0)
    info = b"INFO" + b"ISFT" + struct.pack("<I", 14) + b"Lavf61.7.100\x00\x00"
    odd = b"abc"
    body = (
        b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"fact"
        + struct.pack("<I", 4)
        + struct.pack("<I", frames)
        + b"LIST"
        + struct.pack("<I", len(info))
        + info
        + b"junk"
        + struct.pack("<I", len(odd))
        + odd
        + b"\x00"
        + b"data"
        + struct.pack("<I", frames * block)
    )
    return b"RIFF" + struct.pack("<I", len(body) + frames * block) + body + b"\x00" * 64


def _three_narrations(voiceover: dict | None = None) -> object:
    scenes = [
        {"id": f"s{i}", "type": "title", "title": f"Card {i}", "narration": text}
        for i, text in enumerate(("Too much noise.", "Not enough context.", "Filigran connects both."), start=1)
    ]
    return parse_video_spec({"title": "Demo", "scenes": scenes, **({"voiceover": voiceover} if voiceover else {})})


def test_a_spoken_narration_is_measured_from_its_wav_header(tmp_path):
    assert voice.wav_seconds(_wav_head(3.25)) == pytest.approx(3.25)
    assert voice.wav_seconds(_wav_head(0.8, rate=24000, channels=1)) == pytest.approx(0.8)
    pcm = tmp_path / "pcm.wav"
    with wave.open(str(pcm), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(22050)
        out.writeframes(b"\x00\x00" * 22050 * 2)
    assert voice.wav_seconds(pcm.read_bytes()[:4096]) == pytest.approx(2.0)
    assert voice.wav_seconds(b"ID3 an mp3") is None


def test_a_narration_s_length_is_read_from_the_voice_cache_once(monkeypatch):
    from collections import OrderedDict

    from app.services.file_storage import (FileNotFoundInStorageError,
                                           file_storage)

    reads: list[str] = []

    async def read_range(name, _offset, _length):
        reads.append(name)
        if name.endswith(f"{_digest('gone')}.wav"):
            raise FileNotFoundInStorageError(name)
        return _wav_head(4.5)

    monkeypatch.setattr(voice, "_SECONDS", OrderedDict())
    monkeypatch.setattr(file_storage, "read_range", read_range)
    digest = _digest("spoken")
    assert asyncio.run(voice.spoken_seconds(digest)) == pytest.approx(4.5)
    assert asyncio.run(voice.spoken_seconds(digest)) == pytest.approx(4.5)
    assert reads == [f"video-studio/voice-cache/{digest}.wav"]
    assert asyncio.run(voice.spoken_seconds(_digest("gone"))) is None


def test_the_preview_and_the_render_ask_the_voice_cache_for_the_same_narrations(monkeypatch, tmp_path):
    from app.services.file_storage import file_storage

    spec = _three_narrations({"pronunciations": [{"text": "Filigran", "say": "Fili-gran"}], "style": "Warm."})
    lines = voice.lines_of(spec)
    assert [line.scene_id for line in lines] == ["s1", "s2", "s3"]
    assert (lines[1].previous_text, lines[1].next_text) == (lines[0].text, lines[2].text)
    asked: list[str] = []

    async def download_to_path(name, path, *, missing_ok=False):
        asked.append(name)
        Path(path).write_bytes(_wav_head(1.0))

    monkeypatch.setattr(file_storage, "download_to_path", download_to_path)
    words = voice.lexicon_of(spec.voiceover)
    for line in lines:
        asyncio.run(
            voice.synthesize(
                PLATFORM,
                text=line.text,
                voice=spec.voiceover.voice,
                style=spec.voiceover.style,
                speed=spec.voiceover.speed,
                out_path=str(tmp_path / "voice.wav"),
                previous_text=line.previous_text,
                next_text=line.next_text,
                lexicon=words,
            )
        )
    assert asked == [
        f"video-studio/voice-cache/{voice.digest_of(PLATFORM, line, spec.voiceover, words)}.wav" for line in lines
    ]
    # A narration that writes no lexicon term keeps the digest it had before the lexicon existed (and before #3006).
    plain = voice.Line("s9", "Too much noise.", None, None)
    assert voice.digest_of(PLATFORM, plain, spec.voiceover, words) == voice.cache_digest(
        "elevenlabs", str(PLATFORM_ID), "eleven_v4", "v-rachel", "Warm.", 1.0, "Too much noise.", None, None, "chain1"
    )


def test_a_voice_token_names_one_narration_for_one_reader():
    from app.services.video_studio import media

    reader = uuid.uuid4()
    token, _expires = media.mint_voice_token(_digest("s1"), reader)
    assert media.decode_voice_token(token) == (_digest("s1"), reader)
    # Stable within its window, so the editor's player keeps its source across previews.
    assert media.mint_voice_token(_digest("s1"), reader)[0] == token
    music_token, _expires = media.mint_music_token({"kind": "track", "ref": "signal"}, reader)
    with pytest.raises(media.MediaTokenError):
        media.decode_voice_token(music_token)


def _voice_world(monkeypatch, *, spoken: dict[str, float], failed: dict[str, str]) -> list[str]:
    prepared: list[str] = []

    async def resolve(_db, _user_id, _voiceover):
        return PLATFORM

    async def spoken_seconds(digest):
        return next((seconds for name, seconds in spoken.items() if _digest(name) == digest), None)

    async def failure(digest):
        return next((reason for name, reason in failed.items() if _digest(name) == digest), None)

    async def prepare(_target, _user, lines, _voiceover, _lexicon=None):
        prepared.extend(line.scene_id for line, _digest_of in lines)
        return {digest for _line, digest in lines}

    monkeypatch.setattr(voice, "resolve", resolve)
    monkeypatch.setattr(voice, "digest_of", lambda _target, line, _voiceover, *_a, **_k: _digest(line.scene_id))
    monkeypatch.setattr(voice, "spoken_seconds", spoken_seconds)
    monkeypatch.setattr(voice, "failure", failure)
    monkeypatch.setattr(voice, "prepare", prepare)
    return prepared


def test_the_preview_plays_what_is_spoken_and_a_manager_s_draft_speaks_the_rest(monkeypatch):
    from app.services.video_studio import preview

    prepared = _voice_world(monkeypatch, spoken={"s1": 2.5}, failed={"s2": "The provider refused the voice."})
    user = SimpleNamespace(id=uuid.uuid4(), email="maker@example.com")
    state, lines = asyncio.run(preview._voice(object(), _three_narrations(), user, speak=True))
    assert state == {"state": "on", "volume": 1.0, "error": None}
    assert lines["s1"]["state"] == "ready" and lines["s1"]["seconds"] == 2.5
    assert "/api/v1/video-studio/voice/" in lines["s1"]["audio_url"]
    # What was spoken whatever its token: the editor's player keeps its source while it is the same.
    assert lines["s1"]["key"] == _digest("s1")
    assert lines["s2"] == {"state": "failed", "error": "The provider refused the voice."}
    assert lines["s3"] == {"state": "speaking"} and prepared == ["s3"]
    # A reader's preview speaks nothing: it plays what is spoken already.
    prepared.clear()
    _state, lines = asyncio.run(preview._voice(object(), _three_narrations(), user, speak=False))
    assert lines["s3"] == {"state": "none"} and prepared == []
    # Captions only, or no speech model: said, nothing spoken.
    state, lines = asyncio.run(preview._voice(object(), _three_narrations({"enabled": False}), user, speak=True))
    assert state["state"] == "off" and lines == {} and prepared == []


def test_the_preview_plans_a_spoken_narration_at_its_measured_length(monkeypatch):
    from app.services.video_studio import preview, templates

    async def no_problems(*_args, **_kwargs):
        return []

    async def no_template(*_args, **_kwargs):
        return None

    async def plain_theme(*_args, **_kwargs):
        return {}, {}, [], {}

    async def spoken_voice(_db, spec, _user, *, speak, lexicon=None):
        return {"state": "on", "volume": 0.9, "error": None}, {
            "s1": {"state": "ready", "seconds": 9.0, "audio_url": "/v"}
        }

    async def own_lexicon(_db, voiceover):
        return voice.lexicon_of(voiceover)

    monkeypatch.setattr(lexicon_store, "for_voiceover", own_lexicon)
    monkeypatch.setattr(projects, "verify_references", no_problems)
    monkeypatch.setattr(templates, "resolve_for_spec", no_template)
    monkeypatch.setattr(preview, "_theme", plain_theme)
    monkeypatch.setattr(preview, "_voice", spoken_voice)
    draft = {
        "title": "Demo",
        "freestyle": True,
        "scenes": [{"id": "s1", "type": "title", "title": "Hello", "duration": 3, "narration": "Hi."}],
    }
    project = VideoProject(id=uuid.uuid4(), user_id=uuid.uuid4(), title="Demo", spec=draft, revision=1)
    result = asyncio.run(preview.build_preview(object(), project, SimpleNamespace(id=uuid.uuid4()), draft))
    line = result["narration"][0]
    assert (line["seconds"], line["state"], line["audio_url"]) == (9.0, "ready", "/v")
    # Two words paced would last a second: the measured voice holds the card for nine.
    scene = result["document"]["scenes"][0]
    assert scene["end"] - scene["start"] >= 9.0 + line["start"]
    assert result["voice"]["volume"] == 0.9


def test_a_narration_is_spoken_once_as_its_maker_whatever_the_previews(monkeypatch):
    from app.llm.router import SpeechTarget

    claimed: set[str] = set()
    released: list[tuple[str, str | None]] = []
    said: list[tuple[str, identity.LLMCallerIdentity]] = []

    async def claim(digest):
        if digest in claimed:
            return False
        claimed.add(digest)
        return True

    async def release(digest, error):
        released.append((digest, error))

    async def synthesize(_target, *, text, out_path, **_kwargs):
        said.append((text, identity.resolve_llm_caller()))
        if text == "Broken.":
            raise RuntimeError("The provider refused the voice.")
        return "marin", []

    monkeypatch.setattr(voice, "_TASKS", {})
    monkeypatch.setattr(voice, "_claim", claim)
    monkeypatch.setattr(voice, "_release", release)
    monkeypatch.setattr(voice, "synthesize", synthesize)
    maker = _maker()
    target = SpeechTarget(
        provider=object(),
        model="gpt-4o-mini-tts",
        config=SimpleNamespace(id=PLATFORM_ID, provider="openai", display_name="OpenAI"),
    )
    voiceover = _spec().voiceover
    lines = [(voice.Line("s1", "Hello.", None, None), "d1"), (voice.Line("s2", "Broken.", None, None), "d2")]

    async def previews():
        first = await voice.prepare(target, maker, lines, voiceover)
        second = await voice.prepare(target, maker, lines, voiceover)
        await asyncio.gather(*list(voice._TASKS.values()))
        third = await voice.prepare(target, maker, lines[:1], voiceover)
        return first, second, third

    first, second, third = asyncio.run(previews())
    assert first == second == {"d1", "d2"} and third == {"d1"}
    caller = identity.LLMCallerIdentity(user_id=maker.id, email="maker@example.com")
    assert said == [("Hello.", caller), ("Broken.", caller)]
    assert released == [("d1", None), ("d2", "The provider refused the voice.")]


def test_the_editor_plays_a_spoken_narration_by_its_token(monkeypatch, tmp_path):
    from app.api.v1 import video_studio as api
    from app.services.video_studio import media
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    audio = tmp_path / "voice.m4a"
    audio.write_bytes(b"\x00\x00\x00\x18ftypM4A ")
    reader = _maker()

    async def preview_audio(digest):
        return audio if digest == _digest("s1") else None

    class _Db:
        async def get(self, _model, _key):
            return reader

    @asynccontextmanager
    async def session():
        yield _Db()

    monkeypatch.setattr(voice, "preview_audio", preview_audio)
    monkeypatch.setattr(api, "async_session", session)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1/video-studio")
    client = TestClient(app)
    token, _expires = media.mint_voice_token(_digest("s1"), reader.id)
    played = client.get(f"/api/v1/video-studio/voice/{token}")
    assert played.status_code == 200 and played.headers["content-type"] == "audio/mp4"
    unspoken, _expires = media.mint_voice_token(_digest("s2"), reader.id)
    assert client.get(f"/api/v1/video-studio/voice/{unspoken}").status_code == 404
    assert client.get("/api/v1/video-studio/voice/not-a-token").status_code == 404
