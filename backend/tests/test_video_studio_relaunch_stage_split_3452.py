"""A relaunched whole render says where its time to drawing again went, stage by stage (issue #3452). Synthetic rows.

* ``record_resumed_from`` keeps the seconds of each stage before the drawing on the newest relaunch
  (``stages_before_drawing``), rounded to a tenth, a value that is not a number left out;
* the line ``get_video_jobs`` reads names each stage with its seconds after the time to drawing again;
* a relaunch recorded without stages keeps its line as before.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.models.video_studio import JOB_RUNNING
from app.services.video_studio import jobs, render_process


def _store(monkeypatch, row: SimpleNamespace) -> None:
    async def load(_kind, _job_id):
        return row

    async def mark_if_open(_kind, _job_id, **changes):
        for name, value in changes.items():
            setattr(row, name, value)
        return True

    monkeypatch.setattr(jobs, "load", load)
    monkeypatch.setattr(jobs, "mark_if_open", mark_if_open)


def _relaunched() -> SimpleNamespace:
    at = (datetime.now(UTC) - timedelta(seconds=200)).isoformat()
    entry = {"at": at, "attempt": 1, "attempts": 3, "after": "after a deploy", "progress": 57, "frames_kept": 0}
    return SimpleNamespace(id=uuid.uuid4(), status=JOB_RUNNING, progress=57, relaunches=[entry])


async def test_the_stages_before_the_drawing_are_kept_on_the_relaunch(monkeypatch):
    row = _relaunched()
    _store(monkeypatch, row)
    stages = {"media": 61.234, "figures": 98.04, "inserts": 22.5, "other": 14.96, "bad": "x", "flag": True}
    assert await render_process.record_resumed_from(str(row.id), 27304, stages=stages) is True
    assert row.relaunches[-1]["stages_before_drawing"] == {
        "media": 61.2,
        "figures": 98.0,
        "inserts": 22.5,
        "other": 15.0,
    }
    took = row.relaunches[-1]["drawing_after_seconds"]
    assert render_process.relaunch_line(row.relaunches).endswith(
        f"resumed from frame 27,304 {took} s after its relaunch (media 61.2 s, figures 98 s, inserts 22.5 s, other 15 s)."
    )


async def test_a_relaunch_recorded_without_stages_keeps_its_line(monkeypatch):
    row = _relaunched()
    _store(monkeypatch, row)
    assert await render_process.record_resumed_from(str(row.id), 900, stages={}) is True
    assert "stages_before_drawing" not in row.relaunches[-1]
    took = row.relaunches[-1]["drawing_after_seconds"]
    assert render_process.relaunch_line(row.relaunches).endswith(f"resumed from frame 900 {took} s after its relaunch.")
