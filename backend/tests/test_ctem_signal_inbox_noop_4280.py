# SPDX-License-Identifier: Apache-2.0

"""Deliveries no recorder can use are settled ``recorded_noop`` before the scope gate (#4280).

One gate only (#4282): the pre-filter applies the existing exclusions and nothing else: no listener
row matches the delivery (no listener for that entity type or event), or the cached exclusion maps
take its source or integration off. A tracked-organization delivery, an analyst mark, an OpenAEV
delivery, or one the exclusion maps are not cached for, always records.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services import ctem_signal_inbox as inbox
from app.services import ctem_signal_listeners as listeners
from app.services import ctem_signal_sources as sources


class _Row:
    trigger_path = "relevant_threat"
    source = ""


@pytest.fixture
def _no_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "cached_exclusions", lambda: None)
    monkeypatch.setattr(sources, "cached_integration_exclusions", lambda: None)


def _matching(monkeypatch: pytest.MonkeyPatch, found: Any) -> None:
    monkeypatch.setattr(listeners, "match", lambda *_a: found)


def test_an_opencti_delivery_no_listener_matches_is_a_noop(monkeypatch: pytest.MonkeyPatch, _no_cache: None) -> None:
    _matching(monkeypatch, None)
    assert inbox.settles_as_noop("opencti", "update", {"data": {"type": "note"}}, "i", verified=True)


def test_a_matched_delivery_with_no_cached_exclusion_records(monkeypatch: pytest.MonkeyPatch, _no_cache: None) -> None:
    _matching(monkeypatch, (_Row(), {}))
    assert not inbox.settles_as_noop("opencti", "update", {"data": {"type": "indicator"}}, "i", verified=True)


def test_a_source_excluded_in_the_cached_map_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    _matching(monkeypatch, (_Row(), {}))
    monkeypatch.setattr(sources, "cached_exclusions", lambda: ("org", {"relevant_threat": {("opencti", "listener")}}))
    monkeypatch.setattr(sources, "cached_integration_exclusions", lambda: None)
    monkeypatch.setattr(sources, "is_excluded", lambda excluded, path, *_a: path in excluded)
    assert inbox.settles_as_noop("opencti", "update", {"data": {"type": "indicator"}}, "i", verified=True)


def test_an_integration_excluded_in_the_cached_map_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    _matching(monkeypatch, (_Row(), {}))
    monkeypatch.setattr(sources, "cached_exclusions", lambda: None)
    monkeypatch.setattr(sources, "cached_integration_exclusions", lambda: ("org", {"x": {"i"}}))
    monkeypatch.setattr(sources, "integration_excluded", lambda *_a: True)
    assert inbox.settles_as_noop("opencti", "update", {"data": {"type": "indicator"}}, "i", verified=True)


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"type": "report"}, inbox.TRACKED_KEY: ["org-1"]},
        {"data": {"type": "grouping"}},
    ],
)
def test_a_tracked_organization_or_an_analyst_mark_always_records(
    monkeypatch: pytest.MonkeyPatch, _no_cache: None, payload: dict[str, Any]
) -> None:
    _matching(monkeypatch, None)
    assert not inbox.settles_as_noop("opencti", "update", payload, "i", verified=True)


def test_an_openaev_delivery_always_records(monkeypatch: pytest.MonkeyPatch, _no_cache: None) -> None:
    _matching(monkeypatch, None)
    assert not inbox.settles_as_noop("openaev", "update", {}, "i", verified=True)


async def test_the_drain_settles_noops_without_recording_them(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from app.core import database

    rows = [
        SimpleNamespace(
            id=i,
            provider="opencti",
            integration_id="i",
            event_key="update",
            payload={"noop": i % 2 == 0},
            verified=True,
            attempts=0,
            created_at=i,
        )
        for i in range(6)
    ]
    recorded: list[Any] = []
    deleted: list[Any] = []
    stamped: list[Any] = []

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_e: Any) -> bool:
            return False

        async def commit(self) -> None:
            return None

    async def claim(_db: Any, limit: int, **_k: Any) -> list[Any]:
        return rows[:limit]

    async def record(provider: str, integration_id: str, event_key: str, payload: dict[str, Any], **_k: Any) -> bool:
        recorded.append(payload)
        return True

    async def delete_one(row_id: Any) -> None:
        deleted.append(row_id)

    async def delete_many(row_ids: list[Any]) -> None:
        deleted.extend(row_ids)

    async def stamp(provider: str, integration_id: str, **_k: Any) -> bool:
        stamped.append(integration_id)
        return True

    async def nothing_superseded(_batch: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(inbox, "claim", claim)
    monkeypatch.setattr(inbox, "record", record)
    monkeypatch.setattr(inbox, "_delete", delete_one)
    monkeypatch.setattr(inbox, "_delete_many", delete_many)
    monkeypatch.setattr(inbox, "_superseded", nothing_superseded)
    monkeypatch.setattr(sources, "note_delivery", stamp)
    monkeypatch.setattr(inbox, "settles_as_noop", lambda _p, _e, payload, _i, *, verified: bool(payload.get("noop")))
    counts = await inbox.drain(10)
    assert counts["recorded_noop"] == 3 and counts["recorded"] == 3
    assert all(not p["noop"] for p in recorded)
    assert sorted(deleted) == list(range(6))
    # The integration's last delivery is stamped once for the batch, as record() would have.
    assert stamped == ["i"]


def test_recorded_noop_counts_as_settled() -> None:
    from app.services.ctem_signal_inbox_metrics import SETTLED_OUTCOMES

    assert "recorded_noop" in SETTLED_OUTCOMES
