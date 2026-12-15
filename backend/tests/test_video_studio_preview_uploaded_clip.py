"""An uploaded video plans in the editor preview on its real length (#3462).

A clip cut from an upload past its 4th second used to plan on a 4 s
placeholder: the timeline clamped its trim to the placeholder's end and the
picture held one frame while the voice ran on. The preview now reads the
upload's probed numbers (kept by file, as the render's bezel tracker keeps
them), as a clip scene, a screen insert's source and a statement's backdrop.
"""

import asyncio
import uuid
from types import SimpleNamespace

from app.models.file_attachment import FileAttachment
from app.models.video_studio import VideoProject
from app.services.video_studio import (encoder, preview, projects,
                                       render_cache, templates, timeline)
from app.services.video_studio.insert_bezels import MEDIA_KIND

UPLOAD = "00000000-0000-0000-0000-0000000012f1"
PICTURE = "00000000-0000-0000-0000-0000000012f2"


def _row(file_id: str, content_type: str) -> FileAttachment:
    return FileAttachment(
        id=uuid.UUID(file_id),
        filename="film.mp4",
        content_type=content_type,
        size=1,
        s3_object_name=f"video-studio/{file_id}.mp4",
        source="video_upload",
    )


class _DB:
    def __init__(self, *rows: FileAttachment):
        self._rows = {str(row.id): row for row in rows}

    async def get(self, model, key):
        return self._rows.get(str(key)) if model is FileAttachment else None


def _probed(monkeypatch, *, kept: dict | None = None) -> list[str]:
    """A 12 s upload behind the store: its probe, counted, and the kept numbers."""
    store: dict[str, dict] = {UPLOAD: kept} if kept else {}
    probes: list[str] = []

    async def get_json(kind, digest):
        assert kind == MEDIA_KIND
        return store.get(digest)

    async def put_json(kind, digest, value):
        store[digest] = value

    async def download_to_path(object_name, path, **_kwargs):
        open(path, "wb").close()

    async def probe(path):
        probes.append(path)
        return encoder.MediaInfo(12.0, 1280, 720, 25.0, 300, True, True)

    from app.services.file_storage import file_storage

    monkeypatch.setattr(render_cache, "get_json", get_json)
    monkeypatch.setattr(render_cache, "put_json", put_json)
    monkeypatch.setattr(file_storage, "download_to_path", download_to_path)
    monkeypatch.setattr(encoder, "probe", probe)
    return probes


def test_an_upload_is_probed_once_then_read_from_what_is_kept(monkeypatch):
    probes = _probed(monkeypatch)
    db = _DB(_row(UPLOAD, "video/mp4"))
    first = asyncio.run(preview.uploaded_video(db, UPLOAD))
    second = asyncio.run(preview.uploaded_video(db, UPLOAD))
    assert first == second == timeline.ClipMedia(12.0, 1280, 720, 25.0, 300, True)
    assert len(probes) == 1


def test_an_upload_that_cannot_be_probed_plans_at_the_placeholder(monkeypatch):
    _probed(monkeypatch)

    async def broken(path):
        raise RuntimeError("ffprobe exited 1")

    monkeypatch.setattr(encoder, "probe", broken)
    media = asyncio.run(preview.uploaded_video(_DB(_row(UPLOAD, "video/mp4")), UPLOAD, has_audio=True))
    assert media.duration == 4.0 and media.has_audio
    # A file that is gone, or no video, plans at the placeholder too.
    assert asyncio.run(preview.uploaded_video(_DB(), UPLOAD)).duration == 4.0
    assert asyncio.run(preview.uploaded_video(_DB(_row(PICTURE, "image/png")), PICTURE)).duration == 4.0


def _build(monkeypatch, scenes: list[dict]) -> dict:
    async def nothing(*_args, **_kwargs):
        return []

    async def no_template(*_args, **_kwargs):
        return None

    async def plain_theme(*_args, **_kwargs):
        return {}, {}, [], {}

    async def no_size(*_args, **_kwargs):
        return None

    monkeypatch.setattr(projects, "verify_references", nothing)
    monkeypatch.setattr(templates, "resolve_for_spec", no_template)
    monkeypatch.setattr(preview, "_theme", plain_theme)
    monkeypatch.setattr(preview, "overlay_picture_size", no_size)
    draft = {"title": "Film", "freestyle": True, "scenes": scenes}
    user = SimpleNamespace(id=uuid.uuid4(), role="user", is_admin=False, email="user@example.com", is_active=True)
    project = VideoProject(id=uuid.uuid4(), user_id=user.id, title="Film", spec=draft, revision=1)
    return asyncio.run(preview.build_preview(_DB(_row(UPLOAD, "video/mp4")), project, user, draft))


def test_three_clips_cut_from_one_upload_each_play_their_own_part(monkeypatch):
    _probed(monkeypatch, kept={"duration": 12.0, "width": 1280, "height": 720, "fps": 25.0, "frame_count": 300})
    trims = [(0.5, 4.0), (4.0, 7.5), (7.5, 11.5)]
    scenes = [
        {"id": f"c{n}", "type": "clip", "file_id": UPLOAD, "trim_start": start, "trim_end": end}
        for n, (start, end) in enumerate(trims)
    ]
    document = _build(monkeypatch, scenes)["document"]
    planned = {scene["id"]: scene for scene in document["scenes"]}
    for n, (start, end) in enumerate(trims):
        scene = planned[f"c{n}"]
        time_map = scene["time_map"]
        assert time_map[0][1] == start, time_map
        # The picture moves forward through the trim, never held at the placeholder's 4 s.
        assert time_map[-1][1] > start and max(point[1] for point in time_map) <= end + 1e-6
        assert scene["src_frames"] == 300 and scene["src_fps"] == 25.0


def test_a_video_backdrop_plans_on_the_upload_length(monkeypatch):
    _probed(monkeypatch, kept={"duration": 12.0, "width": 1280, "height": 720, "fps": 25.0, "frame_count": 300})
    scenes = [
        {
            "id": "s",
            "type": "statement",
            "lines": ["Signal"],
            "duration": 3,
            "backdrop": {"file_id": UPLOAD, "trim_start": 7.5},
        }
    ]
    backdrop = _build(monkeypatch, scenes)["document"]["scenes"][0]["backdrop"]
    assert backdrop["kind"] == "video"
    assert backdrop["time_map"][0][1] == 7.5 and backdrop["time_map"][-1][1] > 7.5


def test_an_uploaded_video_as_an_insert_source_plans_on_its_length(monkeypatch):
    _probed(monkeypatch)
    found = asyncio.run(preview.insert_source(_DB(_row(UPLOAD, "video/mp4")), "file", UPLOAD))
    assert found is not None
    file_id, media = found
    assert str(file_id) == UPLOAD and isinstance(media, timeline.ClipMedia) and media.duration == 12.0
