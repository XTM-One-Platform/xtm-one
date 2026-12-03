"""delete_video_recordings and the sweep of recordings no video places (issue #3390, slice 1).

* a dry run lists the caller's unplaced takes and deletes nothing;
* a delete removes their rows and frees their files;
* a recording a video places is refused by id, one still recording too;
* the hourly sweep deletes ready recordings no video places after
  ``video_studio_unplaced_recording_hours`` and keeps the ones a video names.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.models.video_studio import JOB_READY, JOB_RUNNING, VideoTake
from app.services.builtin_tools import video_studio as tool
from app.services.video_studio import recording_cleanup, retention
from app.tools.base import ToolCall

OWNER = uuid.UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)


def _take(name: str, *, status: str = JOB_READY, hours_ago: float = 48) -> VideoTake:
    made = NOW - timedelta(hours=hours_ago)
    return VideoTake(
        id=uuid.uuid4(),
        user_id=OWNER,
        name=name,
        status=status,
        keep=False,
        script={},
        created_at=made,
        file_id=uuid.uuid4(),
    )


class _World:
    """The caller's takes, the ones a video places, what was deleted and purged."""

    def __init__(self, takes: list[VideoTake], placed: set[uuid.UUID] = frozenset()):
        self.takes, self.placed = takes, set(placed)
        self.deleted: list[VideoTake] = []
        self.committed = False

    async def execute(self, statement, *_a, **_k):
        rows = [t for t in self.takes if t not in self.deleted]
        params = statement.compile().params
        wanted = None
        for value in params.values():
            if isinstance(value, list | tuple) and value and isinstance(value[0], uuid.UUID):
                wanted = {str(v) for v in value}
        if wanted is not None:
            rows = [t for t in rows if str(t.id) in wanted]
        else:
            cutoffs = [v for v in params.values() if isinstance(v, datetime)]
            if cutoffs:
                rows = [t for t in rows if t.status == JOB_READY and t.created_at < min(cutoffs)]
            rows = [t for t in rows if t.id not in self.placed]
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows)))

    async def delete(self, row):
        self.deleted.append(row)

    async def commit(self):
        self.committed = True


@pytest.fixture
def world(monkeypatch):
    def build(takes, placed=()):
        w = _World(takes, set(placed))

        async def referenced(_db, asset_id, _kind):
            return asset_id in w.placed

        async def repairing(_db):
            return set()

        async def cancel(*_a, **_k):
            return None

        async def forget(_db, files):
            return [f"key/{f}" for f in files if f]

        from app.services.video_studio import assets, jobs, library

        monkeypatch.setattr(retention, "_referenced", referenced)
        monkeypatch.setattr(retention, "repaired_now", repairing)
        monkeypatch.setattr(jobs, "cancel", cancel)
        monkeypatch.setattr(assets, "forget_files", forget)
        monkeypatch.setattr(library, "owned_files", lambda _kind, row: [row.file_id])
        return w

    return build


def test_the_ask_is_ids_or_the_unplaced_selector():
    with pytest.raises(recording_cleanup.CleanupError):
        recording_cleanup.Ask.parse()
    with pytest.raises(recording_cleanup.CleanupError):
        recording_cleanup.Ask.parse(recording_ids=["a"], select="unplaced")
    with pytest.raises(recording_cleanup.CleanupError):
        recording_cleanup.Ask.parse(select="unplaced", older_than_hours=-1)
    ask = recording_cleanup.Ask.parse(select="unplaced", older_than_hours="6", dry_run=True)
    assert ask.older_than_hours == 6 and ask.dry_run and not ask.ids


def test_a_dry_run_lists_the_unplaced_takes_and_deletes_nothing(world):
    rejected, placed = _take("Rejected"), _take("Placed")
    w = world([rejected, placed], placed={placed.id})
    ask = recording_cleanup.Ask.parse(select="unplaced", older_than_hours=24, dry_run=True)
    outcome = asyncio.run(recording_cleanup.run(w, SimpleNamespace(id=OWNER), ask, now=NOW))
    assert [i.recording_id for i in outcome.items] == [str(rejected.id)]
    assert outcome.deleted == 0 and w.deleted == []
    assert "Dry run: 1 recording(s) would be deleted" in recording_cleanup.answer_text(outcome)


def test_a_delete_frees_the_files_and_a_placed_take_is_refused_by_id(world):
    rejected, placed, live = _take("Rejected"), _take("Placed"), _take("Live", status=JOB_RUNNING)
    w = world([rejected, placed, live], placed={placed.id})
    ask = recording_cleanup.Ask.parse(recording_ids=[str(rejected.id), str(placed.id), str(live.id), "nope"])
    outcome = asyncio.run(recording_cleanup.run(w, SimpleNamespace(id=OWNER), ask, now=NOW))
    assert w.deleted == [rejected] and outcome.deleted == 1
    assert outcome.storage_keys == [f"key/{rejected.file_id}"]
    refused = {i.recording_id: i.reason for i in outcome.refused}
    assert "a video places it" in refused[str(placed.id)]
    assert "still recording" in refused[str(live.id)]
    assert outcome.unknown == ["nope"]


def test_the_tool_is_declared_and_registered():
    definitions, executor = tool.build_video_studio_tools(None, str(OWNER))
    definition = next(d for d in definitions if d.name == "delete_video_recordings")
    assert set(definition.input_schema["properties"]) == {"recording_ids", "select", "older_than_hours", "dry_run"}
    assert "delete_video_recordings" in executor._handlers


async def test_the_tool_refuses_a_call_naming_nothing(monkeypatch):
    @asynccontextmanager
    async def opened():
        yield SimpleNamespace()

    monkeypatch.setattr(tool, "async_session", opened)
    _defs, executor = tool.build_video_studio_tools(None, str(OWNER))
    answer = await executor.execute_tool(ToolCall(id="c", name="delete_video_recordings", arguments={}))
    assert answer.is_error and "Nothing was deleted." in answer.content


def test_the_sweep_deletes_unplaced_recordings_after_the_period_and_keeps_placed_ones(world, monkeypatch):
    monkeypatch.setattr(settings, "video_studio_unplaced_recording_hours", 24)
    old, fresh, placed = _take("Old", hours_ago=30), _take("Fresh", hours_ago=2), _take("Placed", hours_ago=30)
    w = world([old, fresh, placed], placed={placed.id})
    count, files = asyncio.run(retention._purge_unplaced(w, NOW, 100))
    assert count == 1 and w.deleted == [old] and files == [old.file_id]


def test_the_unplaced_sweep_is_off_at_zero(world, monkeypatch):
    monkeypatch.setattr(settings, "video_studio_unplaced_recording_hours", 0)
    w = world([_take("Old", hours_ago=300)])
    assert asyncio.run(retention._purge_unplaced(w, NOW, 100)) == (0, [])
    assert w.deleted == []
