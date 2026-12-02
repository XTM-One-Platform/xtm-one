"""A relaunched whole render says the frames it drew again (#3452). Synthetic rows only.

* ``frames_reached`` reads how far the drawing stood from the percent the relaunch recorded, never from a percent
  that is only the floor an earlier relaunch set;
* ``record_resumed_from`` writes ``frames_reached``, ``frames_lost`` and ``video_seconds_lost`` beside the frame it
  resumed from and counts them in ``xtmone_video_render_relaunch_lost_frames_total``;
* ``relaunch_line`` says the frames drawn again.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.models.video_studio import JOB_RUNNING
from app.services import rollout_counters
from app.services.video_studio import jobs, render_process


def _store(monkeypatch, relaunches: list[dict]) -> SimpleNamespace:
    row = SimpleNamespace(id=uuid.uuid4(), status=JOB_RUNNING, progress=12, relaunches=relaunches)

    async def load(_kind, _job_id):
        return row

    async def mark_if_open(_kind, _job_id, **changes):
        for name, value in changes.items():
            setattr(row, name, value)
        return True

    monkeypatch.setattr(jobs, "load", load)
    monkeypatch.setattr(jobs, "mark_if_open", mark_if_open)
    return row


def _counted(monkeypatch) -> list[tuple[int, bool]]:
    counted: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        rollout_counters,
        "count_render_relaunch",
        lambda *, lost_frames, from_start: counted.append((lost_frames, from_start)),
    )
    return counted


def test_frames_reached_reads_the_drawing_band_and_ignores_a_floor():
    # 94 % of a 32,426-frame render: (94 - 12) / 76 of its frames, capped at the whole.
    assert render_process.frames_reached([{"progress": 94}], 32426) == 32426
    assert render_process.frames_reached([{"progress": 50}], 7600) == 3800
    # Before the drawing band, or no total: nothing said.
    assert render_process.frames_reached([{"progress": 11}], 7600) is None
    assert render_process.frames_reached([{"progress": 50}], 0) is None
    # A percent no higher than an earlier relaunch's is the floor a relaunched render reports, not its drawing.
    assert render_process.frames_reached([{"progress": 60}, {"progress": 60}], 7600) is None
    assert render_process.frames_reached([{"progress": 40}, {"progress": 50}], 7600) == 3800


async def test_a_relaunch_from_frame_zero_late_in_the_drawing_is_counted_as_lost(monkeypatch):
    row = _store(monkeypatch, [{"at": None, "progress": 50}])
    counted = _counted(monkeypatch)
    assert await render_process.record_resumed_from(str(row.id), 0, total=7600, fps=25.0) is True
    entry = row.relaunches[-1]
    assert entry["frames_resumed_from"] == 0
    assert entry["frames_reached"] == 3800 and entry["frames_lost"] == 3800
    assert entry["video_seconds_lost"] == 152.0
    assert counted == [(3800, True)]
    assert "resumed from frame 0 (3,800 frames drawn again, 152 s of video)" in render_process.relaunch_line(
        row.relaunches
    )


async def test_a_relaunch_that_kept_its_frames_loses_none(monkeypatch):
    row = _store(monkeypatch, [{"at": None, "progress": 50}])
    counted = _counted(monkeypatch)
    assert await render_process.record_resumed_from(str(row.id), 3900, total=7600, fps=25.0) is True
    entry = row.relaunches[-1]
    assert entry["frames_lost"] == 0
    assert counted == [(0, False)]
    assert "drawn again" not in render_process.relaunch_line(row.relaunches)


async def test_without_a_total_only_the_frame_is_said(monkeypatch):
    row = _store(monkeypatch, [{"at": None, "progress": 50}])
    counted = _counted(monkeypatch)
    assert await render_process.record_resumed_from(str(row.id), 120) is True
    assert row.relaunches[-1]["frames_resumed_from"] == 120
    assert "frames_lost" not in row.relaunches[-1]
    assert counted == []


def test_the_counters_count_and_never_raise():
    before = rollout_counters.RENDER_RELAUNCH_LOST_FRAMES.labels(version=rollout_counters.build_version())._value.get()
    rollout_counters.count_render_relaunch(lost_frames=25, from_start=True)
    after = rollout_counters.RENDER_RELAUNCH_LOST_FRAMES.labels(version=rollout_counters.build_version())._value.get()
    assert after - before == 25
