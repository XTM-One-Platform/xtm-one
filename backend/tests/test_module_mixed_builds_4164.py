"""A module whose processes run two builds reads mixed, not the last heartbeat's (#4164).

Two processes of one module (a rollout, a worker role on another image) heartbeat
with the same ``platform_identifier``: the registration kept one version, so the
overview and the Command Center chips alternated between the two builds, every
flip read as a restart and raised ``integration.version.changed``. The
registration now keeps every build heartbeated inside ``LIVE_VERSION_WINDOW``.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

from app.core.module_versions import (LIVE_VERSION_WINDOW, RegisteredVersion,
                                      compared_version, live_versions,
                                      record_live_version, version_answer,
                                      version_live)
from app.services.health.snapshots import registration_restarted
from app.services.integration_versions import version_change

T0 = datetime(2026, 12, 7, 20, 0, tzinfo=UTC)
A = "7.261207.0-dev.aaaaaaa"
B = "7.261207.0-dev.bbbbbbb"
BEAT = timedelta(minutes=5)


def _alternate(beats: int) -> tuple[dict[str, dict[str, str]], list[tuple[str | None, str]]]:
    """Heartbeats alternating A and B every 5 minutes; the map and each (compared, sent) pair."""
    stored: dict[str, dict[str, str]] | None = None
    previous: str | None = None
    pairs: list[tuple[str | None, str]] = []
    for index in range(beats):
        sent = A if index % 2 == 0 else B
        now = T0 + index * BEAT
        pairs.append((compared_version(stored, previous, sent, now), sent))
        stored = record_live_version(stored, sent, now)
        previous = sent
    return stored or {}, pairs


def test_alternating_builds_are_both_live_and_mixed() -> None:
    stored, _pairs = _alternate(4)
    now = T0 + 3 * BEAT
    live = live_versions(stored, now)
    assert [entry.version for entry in live] == [B, A]
    assert [entry.commit for entry in live] == ["bbbbbbb", "aaaaaaa"]
    registered = RegisteredVersion("opencti", B, "active", T0, now, tuple(live))
    assert registered.mixed


def test_one_version_change_at_most_and_none_on_the_flips() -> None:
    _stored, pairs = _alternate(6)
    changes = [(before, after) for before, after in pairs if version_change(before, after)]
    assert changes == [(A, B)]
    restarts = [
        index
        for index, (before, after) in enumerate(pairs)
        if registration_restarted(before, after, T0 + (index - 1) * BEAT, T0 + index * BEAT)
    ]
    assert restarts == [1]


def test_a_build_gone_past_the_window_drops_out() -> None:
    stored = record_live_version(None, A, T0)
    for minute in (5, 10, 15):
        stored = record_live_version(stored, B, T0 + timedelta(minutes=minute))
    now = T0 + timedelta(minutes=15)
    assert [entry.version for entry in live_versions(stored, now)] == [B]
    assert set(stored) == {f"version:{B}"}
    assert not version_live(stored, A, now)
    # Back after the window: a real change again.
    assert compared_version(stored, B, A, now) == B


def test_a_single_process_upgrade_without_instance_id_is_not_mixed() -> None:
    stored = record_live_version(None, A, T0)
    stored = record_live_version(stored, B, T0 + BEAT)
    now = T0 + BEAT
    assert [entry.version for entry in live_versions(stored, now)] == [B]
    assert compared_version(record_live_version(None, A, T0), A, B, now) == A
    registered = RegisteredVersion("opencti", B, "active", T0, now, tuple(live_versions(stored, now)))
    assert not registered.mixed
    assert "Mixed builds" not in version_answer("OpenCTI", "v", B, registered)


def test_a_superseded_build_seen_again_is_mixed() -> None:
    stored = record_live_version(None, A, T0)
    stored = record_live_version(stored, B, T0 + BEAT)
    now = T0 + 2 * BEAT
    assert compared_version(stored, B, A, now) == A
    stored = record_live_version(stored, A, now)
    assert {entry.version for entry in live_versions(stored, now)} == {A, B}


def test_inside_the_window_edge() -> None:
    stored = record_live_version(None, A, T0)
    assert version_live(stored, A, T0 + LIVE_VERSION_WINDOW)
    assert not version_live(stored, A, T0 + LIVE_VERSION_WINDOW + timedelta(seconds=1))


def test_an_instance_id_keeps_one_build_per_process() -> None:
    stored = record_live_version(None, A, T0, instance="pod-1")
    stored = record_live_version(stored, A, T0 + timedelta(seconds=10), instance="pod-2")
    stored = record_live_version(stored, B, T0 + timedelta(minutes=1), instance="pod-1")
    now = T0 + timedelta(minutes=1)
    assert {entry.version for entry in live_versions(stored, now)} == {A, B}
    assert stored["instance:pod-1"]["version"] == B
    stored = record_live_version(stored, B, T0 + timedelta(minutes=2), instance="pod-2")
    assert [entry.version for entry in live_versions(stored, T0 + timedelta(minutes=2))] == [B]


def test_an_unreadable_map_is_no_live_build() -> None:
    assert live_versions(None, T0) == []
    assert live_versions({"x": "y", 3: {}, "z": {"version": "", "last_seen_at": T0.isoformat()}}, T0) == []
    assert live_versions({"k": {"version": A, "last_seen_at": "not a date"}}, T0) == []
    assert record_live_version("garbage", "", T0) == {}


def test_a_first_registration_and_an_unchanged_version_compare_as_before() -> None:
    assert compared_version(None, None, A, T0) is None
    assert compared_version(None, A, A, T0) == A
    assert compared_version(None, A, B, T0) == A


def test_the_map_stays_bounded() -> None:
    stored: dict[str, dict[str, str]] | None = None
    for index in range(40):
        stored = record_live_version(stored, A, T0 + timedelta(seconds=index), instance=f"pod-{index}")
    assert stored is not None and len(stored) == 20
    assert "instance:pod-39" in stored and "instance:pod-0" not in stored


def test_the_version_answer_names_the_mixed_state() -> None:
    now = T0 + 3 * BEAT
    stored, _pairs = _alternate(4)
    registered = RegisteredVersion("opencti", B, "active", T0, now, tuple(live_versions(stored, now)))
    out = version_answer("OpenCTI", 'OpenCTI version: {"version": "x"}', B, registered)
    assert "Mixed builds" in out
    assert f'"{A}"' in out and f'"{B}"' in out
    single = RegisteredVersion("opencti", B, "active", T0, now, tuple(live_versions(stored, now))[:1])
    assert "Mixed builds" not in version_answer("OpenCTI", "v", B, single)


def test_the_registration_compares_with_the_live_builds_and_stores_them() -> None:
    from app.api.v1 import platform

    source = inspect.getsource(platform.register_platform)
    assert "module_versions.compared_version(" in source
    assert "reg.live_versions = live_versions" in source
    assert "previous_version=compared_platform_version" in source
    assert "registration_restarted(\n            compared_platform_version" in source
    assert "instance=body.instance_id" in source
