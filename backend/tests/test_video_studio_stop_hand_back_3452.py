"""A stopping worker says it stopped only once a render it draws could store its segments and hand itself back (#3452).

The worker's last word (``STATE_STOPPED``) makes it gone: a running worker takes back at once what it still holds.
Said after the reconciler's own 5 s, a render still closing its open segments (``HANDOVER_CLOSE_SECONDS``) was taken
back before they were stored, and resumed without them. The wait grows with the work in flight, never past the
termination grace.
"""

from __future__ import annotations

import time

import pytest

from app.core.config import settings
from app.services import orchestration_reconciler as rec
from app.services.orchestration_adapters import register_builtin_adapters
from app.services.orchestration_adapters import video_studio as adapters
from app.services.video_studio import render_process, render_segments
from app.services.video_studio.jobs import PREVIEW_ADAPTER, RENDER_ADAPTER


@pytest.fixture
def inflight(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    register_builtin_adapters()
    counts: dict[str, int] = {}
    monkeypatch.setattr(rec, "_inflight_by_adapter", counts)
    monkeypatch.setattr(rec, "_stop_asked_at", time.monotonic())
    monkeypatch.setattr(settings, "worker_termination_grace_seconds", 120)
    return counts


def test_a_render_asks_the_time_its_segments_take_to_be_stored() -> None:
    asked = adapters.VideoRenderAdapter().stop_hand_back_seconds
    # The process's close, the segments it left unstored stored by the worker, the hand-back's write.
    assert asked == (
        render_process.HANDOVER_CLOSE_SECONDS + render_segments.KEEP_UNSTORED_SECONDS + adapters.HAND_BACK_WRITE_SECONDS
    )
    assert asked > rec.LEASE_LOSS_STOP_WAIT_SECONDS


def test_nothing_in_flight_and_the_stop_waits_as_before(inflight: dict[str, int]) -> None:
    assert rec.stop_wait_seconds() == rec.LEASE_LOSS_STOP_WAIT_SECONDS


def test_a_render_in_flight_holds_the_last_word_until_it_handed_itself_back(inflight: dict[str, int]) -> None:
    inflight[RENDER_ADAPTER] = 1
    expected = (
        render_process.HANDOVER_CLOSE_SECONDS + render_segments.KEEP_UNSTORED_SECONDS + adapters.HAND_BACK_WRITE_SECONDS
    )
    assert rec.stop_wait_seconds() == pytest.approx(expected, abs=0.5)


def test_a_scene_preview_in_flight_does_too(inflight: dict[str, int]) -> None:
    inflight[PREVIEW_ADAPTER] = 1
    assert rec.stop_wait_seconds() > rec.LEASE_LOSS_STOP_WAIT_SECONDS


def test_the_wait_never_runs_past_the_termination_grace(
    inflight: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    inflight[RENDER_ADAPTER] = 1
    # Kubernetes' 30 s, 22 s of it already spent by the drain: 3 s left after the teardown, the floor holds.
    monkeypatch.setattr(settings, "worker_termination_grace_seconds", 0)
    monkeypatch.setattr(rec, "_stop_asked_at", time.monotonic() - 22)
    assert rec.stop_wait_seconds() == rec.LEASE_LOSS_STOP_WAIT_SECONDS
    # 120 s, 100 s spent: 15 s left after the teardown, under the render's ask.
    monkeypatch.setattr(settings, "worker_termination_grace_seconds", 120)
    monkeypatch.setattr(rec, "_stop_asked_at", time.monotonic() - 100)
    assert rec.stop_wait_seconds() == pytest.approx(120 - 100 - rec.STOP_TEARDOWN_SECONDS, abs=0.5)


def test_a_slot_that_is_no_adapter_asks_for_nothing(inflight: dict[str, int]) -> None:
    inflight["not-an-adapter"] = 1
    assert rec.stop_wait_seconds() == rec.LEASE_LOSS_STOP_WAIT_SECONDS
