"""A content check past the save's bound is never an empty report (issue #3390 reopened, production retest of #3445).

A long film's content check ran past ``QUALITY_CHECK_TIMEOUT_SECS``: the report it
was replaced with held no finding and no unread marker, so the save said nothing
and the render gate passed with the forbidden texts unread. Now the save names the
checks not judged, the gate refuses ``(forbidden_content, unread)``, and the check
runs on in the background: its report, kept for the revision, is read by the next
check.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app.services.video_studio import quality, render_checks


@pytest.fixture
def kept(monkeypatch):
    """An in-memory stand-in for the Redis cache of the reports, the layout measured as clean."""
    store: dict[str, quality.QualityReport] = {}

    async def cached(key):
        return store.get(key)

    async def remember(key, report):
        store[key] = report

    async def layout(*_args, **_kwargs):
        return quality.QualityReport(2, revision=7)

    monkeypatch.setattr(quality, "_cached_report", cached)
    monkeypatch.setattr(quality, "_remember_report", remember)
    monkeypatch.setattr(quality, "_layout_report", layout)
    monkeypatch.setattr(quality, "quality_check_enabled", lambda: True)
    quality._CONTENT_LATER.clear()
    return store


def _slow_content(release: asyncio.Event, report: quality.ContentReport):
    async def check(*_args, **_kwargs):
        await release.wait()
        return report

    return check


def test_a_content_check_past_its_bound_names_what_was_not_judged(kept, monkeypatch):
    async def scenario():
        release = asyncio.Event()
        monkeypatch.setattr(quality, "check_content", _slow_content(release, quality.ContentReport([])))
        report = await quality.check_video_quality(uuid.uuid4(), uuid.uuid4(), expected_revision=7, timeout=0.05)
        release.set()
        return report

    report = asyncio.run(scenario())
    assert not report.findings
    assert any(line.startswith(quality.FORBIDDEN_UNCHECKED) for line in report.unchecked)
    assert any(line.startswith(quality.CONTENT_NOT_JUDGED) for line in report.unchecked)
    said = quality.format_quality_report(report)
    assert "Not judged" in said and "did not finish within 0 s" in said


def test_the_render_gate_refuses_unread_while_the_content_check_runs_on(kept, monkeypatch):
    async def scenario():
        release = asyncio.Event()
        monkeypatch.setattr(quality, "check_content", _slow_content(release, quality.ContentReport([])))
        check = quality.check_video_quality

        async def bounded(*args, **kwargs):
            return await check(*args, **{**kwargs, "timeout": 0.05})

        monkeypatch.setattr(quality, "check_video_quality", bounded)
        project = SimpleNamespace(id=uuid.uuid4(), revision=7)
        reasons = await render_checks._quality_reasons(project, SimpleNamespace(id=uuid.uuid4()), set())
        release.set()
        return reasons

    reasons = asyncio.run(scenario())
    assert reasons and all("(forbidden_content, unread)" in reason.message for reason in reasons)


def test_the_check_finished_in_the_background_is_read_by_the_next_one(kept, monkeypatch):
    banner = quality.QualityFinding(
        0, "s1", "recording", "S1", "forbidden_content", "overloaded", "shows the banner", "content"
    )

    async def scenario():
        release = asyncio.Event()
        calls: list[int] = []

        async def check(*_args, **_kwargs):
            calls.append(1)
            await release.wait()
            return quality.ContentReport([banner])

        monkeypatch.setattr(quality, "check_content", check)
        project_id, user_id = uuid.uuid4(), uuid.uuid4()
        first = await quality.check_video_quality(project_id, user_id, expected_revision=7, timeout=0.05)
        # A second check while the first still runs joins it rather than starting another.
        second = await quality.check_video_quality(project_id, user_id, expected_revision=7, timeout=0.05)
        release.set()
        for _ in range(5):
            await asyncio.sleep(0)
        third = await quality.check_video_quality(project_id, user_id, expected_revision=7, timeout=0.05)
        return first, second, third, calls

    first, second, third, calls = asyncio.run(scenario())
    assert not first.findings and not second.findings
    assert calls == [1, 1]  # the third call reads afresh once the kept run is done
    assert [finding.kind for finding in third.findings] == ["forbidden_content"]
    assert not any(line.startswith(quality.FORBIDDEN_UNCHECKED) for line in third.unchecked)


def test_a_kept_report_is_read_when_the_fresh_check_times_out_again(kept, monkeypatch):
    banner = quality.QualityFinding(
        0, "s1", "recording", "S1", "forbidden_content", "overloaded", "shows the banner", "content"
    )

    async def scenario():
        release = asyncio.Event()
        project_id, user_id = uuid.uuid4(), uuid.uuid4()
        kept[quality._content_key(project_id, user_id, 7, True)] = quality.QualityReport(0, findings=(banner,))
        monkeypatch.setattr(quality, "check_content", _slow_content(release, quality.ContentReport([])))
        report = await quality.check_video_quality(project_id, user_id, expected_revision=7, timeout=0.05)
        release.set()
        return report

    report = asyncio.run(scenario())
    assert [finding.kind for finding in report.findings] == ["forbidden_content"]
    # The kept report never clears the current media: the unread refusal stands until the fresh check ends.
    assert render_checks.unread_forbidden_reasons(report.unchecked)


def test_a_scene_preview_reads_its_own_frames_not_the_film_unread_refusal(monkeypatch):
    # The film's unread forbidden texts hold the whole render; a scene preview reads its own frames inline instead
    # (#3471, which replaced the #3390 rule that every preview kept this refusal).
    unread = render_checks.unread_forbidden_reasons(quality.unjudged_content(40.0, kept=True).unchecked)
    other = render_checks.GateReason("quality", "a finding of another scene", "s2")
    own = render_checks.GateReason("quality", "scene s1: a finding of its own", "s1")
    asked: list[str] = []

    async def no_media(*_args, **_kwargs):
        return []

    async def reasons(*_args, **_kwargs):
        return [*unread, other, own]

    async def its_frames(_db, _spec, scene_id):
        asked.append(scene_id)
        return []

    monkeypatch.setattr(render_checks, "_media_reasons", no_media)
    monkeypatch.setattr(render_checks, "_soft_reasons", no_media)
    monkeypatch.setattr(render_checks, "_quality_reasons", reasons)
    monkeypatch.setattr(render_checks, "preview_forbidden_reasons", its_frames)
    monkeypatch.setattr("app.services.video_studio.spec.parse_video_spec", lambda effective: effective)
    kept = asyncio.run(render_checks.static_reasons(None, None, None, {}, quality="1080p", scene_id="s1"))
    assert kept == [own]
    assert asked == ["s1"]
    # The whole render still holds on them.
    whole = asyncio.run(render_checks.static_reasons(None, None, None, {}, quality="1080p"))
    assert all(reason in whole for reason in unread)


def test_a_content_check_without_a_revision_is_cancelled_and_said_unjudged(kept, monkeypatch):
    cancelled: list[bool] = []

    async def scenario():
        async def check(*_args, **_kwargs):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            return quality.ContentReport([])

        monkeypatch.setattr(quality, "check_content", check)
        report = await quality.check_video_quality(uuid.uuid4(), uuid.uuid4(), timeout=0.05)
        await asyncio.sleep(0)
        return report

    report = asyncio.run(scenario())
    assert cancelled == [True]
    assert any("read by the next save" in line for line in report.unchecked)


def test_unjudged_content_is_never_empty():
    report = quality.unjudged_content(40.0, kept=True)
    assert not report.findings and len(report.unchecked) == 2
    assert render_checks.unread_forbidden_reasons(report.unchecked)
