# SPDX-License-Identifier: Apache-2.0

"""#5058: Sync now on a findings destination card.

The click queues the destination's outbound run for the scheduler's next tick (the path Run now
takes, ``organization_context_sync.queue_now``), never a run inside the request; an off or paused
destination is refused 409; a run already queued or running is left as it is. The card reads
``run_status`` (``queued``, ``running`` or ``None``) until the run lands.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.v1 import exposure_findings as route
from app.services import exposure_destinations as dest
from app.services import organization_context_sync as osync

NOW = datetime(2026, 12, 11, 18, 0, tzinfo=UTC)


def _on(**over: Any) -> SimpleNamespace:
    row = SimpleNamespace(
        id=uuid.uuid4(),
        source="opencti",
        section="findings",
        direction="outbound",
        filters={"push_findings": True},
        enabled=True,
        paused_reason="",
        next_run_at=NOW + timedelta(hours=12),
        owner_user_id=None,
    )
    for key, value in over.items():
        setattr(row, key, value)
    return row


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, int | None]:
    lock: dict[str, int | None] = {"left": None}

    async def left(_sync_id: uuid.UUID) -> int | None:
        return lock["left"]

    monkeypatch.setattr(dest, "_now", lambda: NOW)
    monkeypatch.setattr(osync, "lock_seconds_left", left)
    return lock


async def test_sync_now_queues_the_run_for_the_next_tick(clock: dict) -> None:
    row = _on()
    assert await dest.run_status(row) is None
    assert await dest.sync_now(row, "opencti") is True
    assert row.next_run_at == NOW
    assert await dest.run_status(row) == "queued"


async def test_a_second_click_while_queued_or_running_queues_nothing(clock: dict) -> None:
    queued = _on(next_run_at=NOW - timedelta(seconds=5))
    assert await dest.sync_now(queued, "opencti") is False
    assert queued.next_run_at == NOW - timedelta(seconds=5)

    running = _on()
    clock["left"] = 240
    assert await dest.run_status(running) == "running"
    before = running.next_run_at
    assert await dest.sync_now(running, "opencti") is False
    assert running.next_run_at == before


@pytest.mark.parametrize(
    ("over", "word"),
    [
        ({"filters": {"push_findings": False}}, "off"),
        ({"enabled": False}, "paused"),
        ({"paused_reason": "token lost"}, "paused"),
    ],
)
async def test_an_off_or_paused_destination_is_refused(clock: dict, over: dict, word: str) -> None:
    with pytest.raises(dest.DestinationRefusedError) as refused:
        await dest.sync_now(_on(**over), "opencti")
    assert refused.value.status == 409 and word in refused.value.detail
    # The person reads the product's name, never the module key (UX round 2, B1).
    assert "OpenCTI" in refused.value.detail and "opencti" not in refused.value.detail


async def test_a_paused_destination_never_reads_as_queued(clock: dict) -> None:
    assert await dest.run_status(_on(enabled=False, next_run_at=NOW - timedelta(minutes=1))) is None


class _Db:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, clock: dict) -> dict[str, Any]:
    state: dict[str, Any] = {"row": _on(), "audits": []}

    async def found(_db: object, _module: str) -> SimpleNamespace:
        return state["row"]

    async def audit(_db: object, _user: object, _row: object, summary: str) -> None:
        state["audits"].append(summary)

    async def view(_db: object, module: str, _user_id: object) -> dict[str, Any]:
        return {"module": module, "run_status": await dest.run_status(state["row"])}

    monkeypatch.setattr(route, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(dest, "module_sync", found)
    monkeypatch.setattr(dest, "module_view", view)
    monkeypatch.setattr(route, "_audit_destination", audit)
    return state


async def test_the_route_queues_audits_and_answers_the_card(wired: dict) -> None:
    db, user = _Db(), SimpleNamespace(id=uuid.uuid4())
    answer = await route.sync_destination_module_now("opencti", db=db, user=user)  # type: ignore[arg-type]
    assert answer == {"module": "opencti", "run_status": "queued"}
    assert db.commits == 1 and wired["audits"] == ["Queued a sync now of the findings push to opencti"]

    again = await route.sync_destination_module_now("opencti", db=db, user=user)  # type: ignore[arg-type]
    assert again["run_status"] == "queued"
    assert (db.commits, db.rollbacks, len(wired["audits"])) == (1, 0, 1)


async def test_the_route_answers_409_on_a_paused_destination_and_404_on_an_unknown_one(wired: dict) -> None:
    wired["row"] = _on(enabled=False)
    with pytest.raises(HTTPException) as caught:
        await route.sync_destination_module_now("opencti", db=_Db(), user=SimpleNamespace(id=uuid.uuid4()))  # type: ignore[arg-type]
    assert caught.value.status_code == 409
    with pytest.raises(HTTPException) as unknown:
        await route.sync_destination_module_now("openvas", db=_Db(), user=SimpleNamespace(id=uuid.uuid4()))  # type: ignore[arg-type]
    assert unknown.value.status_code == 404


def test_sync_now_is_routed_before_the_action_route() -> None:
    """``{action}`` would match ``sync-now`` and refuse it: the literal route is declared first."""
    paths = [getattr(r, "path", "") for r in route.router.routes]
    assert paths.index("/destination-modules/{module}/sync-now") < paths.index("/destination-modules/{module}/{action}")
