"""Throwaway videos, recordings and AI shots (#3409): the expiry a tool asks, and the sweep that honours it.

* ``temporary`` reads ``true`` as 6 hours, an ISO-8601 time as that time,
  refuses the past, a time more than 7 days ahead and anything else;
* the sweep deletes a temporary video with its renders, a temporary recording
  or shot no video uses, makes real one a lasting video uses, keeps one only a
  temporary video uses, and never touches what has no expiry or is not due;
* the scheduler runs it every 5 minutes, so a throwaway is gone within 15.

The sweep tests are ``integration``-marked and skip when PostgreSQL is
unreachable, like their neighbours.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.services import wall_clock_schedule
from app.services.video_studio import temporary

NOW = datetime(2026, 12, 2, 6, 0, tzinfo=UTC)


@pytest.mark.parametrize("value", [None, False, "", "false"])
def test_nothing_asked_keeps_it(value) -> None:
    assert temporary.resolve_expiry(value, now=NOW) is None


@pytest.mark.parametrize("value", [True, "true"])
def test_true_expires_it_in_six_hours(value) -> None:
    assert temporary.resolve_expiry(value, now=NOW) == NOW + timedelta(hours=6)


def test_a_time_is_read_as_given_and_a_naive_one_as_utc() -> None:
    assert temporary.resolve_expiry("2026-12-02T09:30:00+01:00", now=NOW) == datetime(2026, 12, 2, 8, 30, tzinfo=UTC)
    assert temporary.resolve_expiry("2026-12-02T10:00:00Z", now=NOW) == datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    assert temporary.resolve_expiry("2026-12-02T10:00:00", now=NOW) == datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "value, said",
    [
        ("2026-12-02T05:00:00Z", "in the past"),
        ("2026-12-20T05:00:00Z", "7 days"),
        ("tomorrow", "not true or an ISO-8601 time"),
        (3, "true or an ISO-8601 expiry time"),
    ],
)
def test_a_wrong_value_is_refused_with_the_reason(value, said) -> None:
    with pytest.raises(temporary.ExpiryError, match=said):
        temporary.resolve_expiry(value, now=NOW)


def test_the_answer_says_when_it_goes() -> None:
    assert temporary.expiry_line(None) == ""
    assert "2026-12-02 12:00 UTC" in temporary.expiry_line(NOW + timedelta(hours=6))


def test_the_sweep_runs_every_five_minutes_from_the_tick() -> None:
    from app.services import autonomous

    job = wall_clock_schedule.TEMPORARY_SWEEP
    assert job.interval == timedelta(minutes=5)
    # Within 15 minutes of an expiry: one interval, plus the tick, well under.
    assert job.interval + temporary.SWEEP_INTERVAL <= timedelta(minutes=15)
    assert "wall_clock_schedule.TEMPORARY_SWEEP" in inspect.getsource(autonomous._run_autonomous_tick_inner)


@pytest.mark.parametrize("tool", ["create_video", "record_browser_demo", "generate_video_clip"])
def test_the_three_tools_take_temporary(tool) -> None:
    from app.services.builtin_tools import video_studio

    source = inspect.getsource(video_studio)
    assert f'name="{tool}"' in source
    assert source.count('"temporary": _TEMPORARY_PROPERTY') == 3


# -- The sweep, against PostgreSQL ----------------------------------------------------------


def _scratch(name: str):
    from tests.scratch_database import ALL_TABLES, scratch_database

    return scratch_database(name, tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True)


def _user(email: str):
    from app.models.user import User

    return User(id=uuid.uuid4(), email=email, hashed_password="x", full_name=email.split("@")[0], role="user")


def _clip(owner, **columns):
    from app.models.video_studio import JOB_READY, VideoClip

    return VideoClip(
        **{
            "user_id": owner.id,
            "provider": "gemini",
            "model": "veo-3",
            "prompt": "A cow",
            "params": {},
            "status": JOB_READY,
            **columns,
        }
    )


def _video(owner, title: str, clip_ids: list, **columns):
    from app.models.video_studio import VideoProject

    scenes = [{"type": "clip", "clip_id": str(clip_id)} for clip_id in clip_ids]
    return VideoProject(user_id=owner.id, title=title, spec={"title": title, "scenes": scenes}, **columns)


@pytest.mark.integration
async def test_the_sweep_deletes_what_expired_and_keeps_what_a_video_needs(monkeypatch) -> None:
    import app.models  # noqa: F401 - registers every table on Base.metadata
    from app.models.video_studio import (JOB_READY, VideoClip, VideoProject,
                                         VideoRender, VideoTake)
    from app.services import file_cleanup
    from app.services.video_studio import figure_cache, retention

    purged: list = []

    async def _purge(keys):
        purged.extend(keys)
        return len(list(keys))

    async def _evict(_project_id):
        return None

    monkeypatch.setattr(file_cleanup, "purge_storage_objects", _purge)
    monkeypatch.setattr(figure_cache, "evict", _evict)
    repairing: set[str] = set()

    async def _repaired_now(_db):
        return set(repairing)

    monkeypatch.setattr(retention, "repaired_now", _repaired_now)
    past, later = NOW - timedelta(minutes=1), NOW + timedelta(hours=1)
    async with _scratch("video_temporary_sweep") as scratch:
        async with scratch.sessions() as db:
            maker = _user("ada@filigran.io")
            db.add(maker)
            await db.flush()
            alone = _clip(maker, expires_at=past)  # expired, no video: deleted
            in_lasting = _clip(maker, expires_at=past)  # expired, a lasting video plays it: made real
            in_throwaway = _clip(maker, expires_at=past)  # expired, only a throwaway video plays it: kept
            not_due = _clip(maker, expires_at=later)  # not due: untouched
            lasting_clip = _clip(maker)  # no expiry: untouched
            # expired, no video, but a repair is made from it: kept a little longer
            in_repair = VideoTake(
                user_id=maker.id, name="Flow", status=JOB_READY, script={}, keep=False, expires_at=past
            )
            db.add_all([alone, in_lasting, in_throwaway, not_due, lasting_clip, in_repair])
            await db.flush()
            repairing.add(str(in_repair.id))
            lasting = _video(maker, "Lasting", [in_lasting.id, lasting_clip.id])
            throwaway_later = _video(maker, "Check later", [in_throwaway.id], expires_at=later)
            throwaway_due = _video(maker, "Check", [lasting_clip.id], expires_at=past)
            db.add_all([lasting, throwaway_later, throwaway_due])
            await db.flush()
            db.add(VideoRender(project_id=throwaway_due.id, user_id=maker.id, revision=1, quality="draft"))
            await db.commit()
            ids = {
                "alone": alone.id,
                "in_lasting": in_lasting.id,
                "in_throwaway": in_throwaway.id,
                "not_due": not_due.id,
                "lasting_clip": lasting_clip.id,
                "lasting": lasting.id,
                "throwaway_later": throwaway_later.id,
                "throwaway_due": throwaway_due.id,
                "in_repair": in_repair.id,
            }
        async with scratch.sessions() as db:
            counts = await temporary.sweep(db, now=NOW)
        assert counts == {"videos": 1, "takes": 0, "clips": 1, "kept": 2, "made_real": 1}
        async with scratch.sessions() as db:
            assert await db.get(VideoProject, ids["throwaway_due"]) is None
            assert await db.get(VideoProject, ids["lasting"]) is not None
            assert await db.get(VideoProject, ids["throwaway_later"]) is not None
            assert await db.get(VideoClip, ids["alone"]) is None
            assert (await db.get(VideoClip, ids["in_lasting"])).expires_at is None
            # Kept until the throwaway using it goes: the next passes look past it.
            assert (await db.get(VideoClip, ids["in_throwaway"])).expires_at == later
            assert (await db.get(VideoTake, ids["in_repair"])).expires_at == NOW + temporary.SWEEP_INTERVAL
            assert (await db.get(VideoClip, ids["not_due"])).expires_at is not None
            assert await db.get(VideoClip, ids["lasting_clip"]) is not None
        # A second pass finds nothing more to do: what it kept is no longer due.
        async with scratch.sessions() as db:
            again = await temporary.sweep(db, now=NOW)
        assert again == {"videos": 0, "takes": 0, "clips": 0, "kept": 0, "made_real": 0}
        # Once the repair ended, the recording goes at the next pass after its new expiry.
        repairing.clear()
        async with scratch.sessions() as db:
            last = await temporary.sweep(db, now=NOW + timedelta(minutes=10))
        assert last == {"videos": 0, "takes": 1, "clips": 0, "kept": 0, "made_real": 0}
