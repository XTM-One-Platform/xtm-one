"""A relaunched whole render says the frames it drew again (#3452). Synthetic rows only.

* ``frames_reached`` reads how far the drawing stood from the percent the relaunch recorded, never from a percent
  that is only the floor an earlier relaunch set;
* ``record_resumed_from`` writes ``frames_reached``, ``frames_lost`` and ``video_seconds_lost`` beside the frame it
  resumed from;
* ``relaunch_line`` says the frames drawn again;
* ``relaunch_totals`` sums them from the render rows, the record ``/metrics`` reads: the render draws in a child
  process whose own counters no scrape reads.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from app.models.video_studio import JOB_RUNNING
from app.services.video_studio import jobs, render_process

if TYPE_CHECKING:
    from app.services.platform_insights.scope import InsightScope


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
    row = _store(monkeypatch, [{"at": None, "progress": 50, "version": "1.0"}])
    assert await render_process.record_resumed_from(str(row.id), 0, total=7600, fps=25.0) is True
    entry = row.relaunches[-1]
    assert entry["frames_resumed_from"] == 0
    assert entry["frames_reached"] == 3800 and entry["frames_lost"] == 3800
    assert entry["video_seconds_lost"] == 152.0
    assert render_process.relaunch_totals([row.relaunches]) == {("true", "1.0"): (1, 3800)}
    assert "resumed from frame 0 (3,800 frames drawn again, 152 s of video)" in render_process.relaunch_line(
        row.relaunches
    )


async def test_a_relaunch_that_kept_its_frames_loses_none(monkeypatch):
    row = _store(monkeypatch, [{"at": None, "progress": 50, "version": "1.0"}])
    assert await render_process.record_resumed_from(str(row.id), 3900, total=7600, fps=25.0) is True
    entry = row.relaunches[-1]
    assert entry["frames_lost"] == 0
    assert render_process.relaunch_totals([row.relaunches]) == {("false", "1.0"): (1, 0)}
    assert "drawn again" not in render_process.relaunch_line(row.relaunches)


async def test_without_a_total_only_the_frame_is_said(monkeypatch):
    row = _store(monkeypatch, [{"at": None, "progress": 50}])
    assert await render_process.record_resumed_from(str(row.id), 120) is True
    assert row.relaunches[-1]["frames_resumed_from"] == 120
    assert "frames_lost" not in row.relaunches[-1]
    assert render_process.relaunch_totals([row.relaunches]) == {}


def test_relaunch_totals_sum_the_rows_per_build_and_skip_what_was_not_measured():
    rows = [
        [
            {"frames_resumed_from": 0, "frames_reached": 3800, "frames_lost": 3800, "version": "a"},
            {"frames_resumed_from": 3800, "frames_reached": 4000, "frames_lost": 200, "version": "b"},
        ],
        [{"frames_resumed_from": 0, "frames_reached": 100, "frames_lost": 100, "version": "a"}],
        [{"frames_resumed_from": 12}, "not an entry", {"frames_lost": "x"}],
        None,
    ]
    assert render_process.relaunch_totals(rows) == {("true", "a"): (2, 3900), ("false", "b"): (1, 200)}


async def test_metrics_sets_the_relaunch_gauges_from_the_render_rows():
    from app.api.v1 import metrics

    rows = [[{"frames_resumed_from": 0, "frames_reached": 50, "frames_lost": 50, "version": "v1"}]]

    class _Result:
        def scalars(self):
            return SimpleNamespace(all=lambda: rows)

    class _Db:
        async def execute(self, _statement):
            return _Result()

    await metrics._read_render_relaunches(_Db(), "p")
    relaunches = metrics.VIDEO_RENDER_RELAUNCHES_GAUGE.labels(from_start="true", version="v1", platform_id="p")
    lost = metrics.VIDEO_RENDER_RELAUNCH_LOST_FRAMES_GAUGE.labels(version="v1", platform_id="p")
    assert relaunches._value.get() == 1
    assert lost._value.get() == 50


async def test_the_metrics_tool_sets_the_relaunch_gauges_before_reading_them(monkeypatch: pytest.MonkeyPatch) -> None:
    # A worker no Prometheus scrape reached holds no relaunch gauge: the tool sets them from the rows first.
    from app.api.v1 import metrics
    from app.services.platform_insights import metrics as insights

    refreshed: list[object] = []

    async def refresh(db: object) -> None:
        refreshed.append(db)
        metrics.VIDEO_RENDER_RELAUNCH_LOST_FRAMES_GAUGE.labels(version="v2", platform_id="p").set(1200)

    monkeypatch.setattr(metrics, "refresh_render_relaunches", refresh)
    scope = cast("InsightScope", SimpleNamespace(platform=True, header=lambda: {"scope": "platform"}))
    db = object()
    result = await insights.query_platform_metrics(
        db, scope, {"series": "xtmone_video_render_relaunch_lost_frames", "labels": {"version": "v2"}}
    )
    assert refreshed == [db]
    assert [row["value"] for row in result["rows"]] == [1200]
    # Another series reads the registry as it stands: no query.
    await insights.query_platform_metrics(db, scope, {"series": "xtmone_quota_usage"})
    assert refreshed == [db]
