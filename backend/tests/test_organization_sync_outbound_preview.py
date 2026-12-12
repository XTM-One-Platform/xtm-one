"""The outbound preview of an organization sync: the run's own plan with ``apply=False``, nothing written."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services import organization_context_outbound as outbound
from app.services import organization_context_sync as osync
from app.services.organization_context_outbound import OutboundPlan


def _sync(direction: str = "outbound", **extra) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        section="assets",
        source="opencrq",
        direction=direction,
        enabled=False,
        paused_reason="",
        filters={},
        outbound_ids={"a-1": "s-1"},
        **extra,
    )


def _plan(rows: int) -> OutboundPlan:
    plan = OutboundPlan(platform="opencrq")
    plan.create = [(f"host-{i}", "high") for i in range(rows)]
    plan.update = [("s-1", "known", "low")]
    plan.linked = [("a-2", "s-2")]
    plan.skipped = ["only-in-opencrq"]
    return plan


@pytest.mark.asyncio
async def test_a_disabled_outbound_sync_is_planned_with_apply_false_and_sampled():
    owner = SimpleNamespace(id=uuid.uuid4())
    seen: dict = {}

    async def fake_owner(db, sync):
        return owner, ""

    async def fake_run(db, sync, *, user_id, apply):
        seen.update(user_id=user_id, apply=apply)
        return _plan(osync.PREVIEW_SAMPLE + 5), {"never": "stored"}

    sync = _sync()
    with patch.object(osync, "_owner", fake_owner), patch.object(outbound, "run_outbound", fake_run):
        answer = await osync.preview_outbound(None, sync)
    assert seen == {"user_id": owner.id, "apply": False}
    assert answer["preview"] is True and answer["written"] is False
    assert answer["counts"]["create"] == osync.PREVIEW_SAMPLE + 5
    assert len(answer["plan"]["create"]) == osync.PREVIEW_SAMPLE
    assert answer["counts"]["update"] == 1 and answer["counts"]["linked"] == 1 and answer["counts"]["skipped"] == 1
    assert answer["counts"]["delete"] == 0 and "delete" not in answer["plan"]
    assert answer["error"] is None
    # The run's new ids are never stored by a preview.
    assert sync.outbound_ids == {"a-1": "s-1"}


@pytest.mark.asyncio
async def test_an_inbound_sync_points_to_the_import_preview():
    answer = await osync.preview_outbound(None, _sync(direction="inbound"))
    assert "run_organization_import" in answer["error"]


@pytest.mark.asyncio
async def test_a_sync_without_its_run_as_user_is_not_previewed():
    async def fake_owner(db, sync):
        return None, "Choose who this sync runs as."

    with patch.object(osync, "_owner", fake_owner):
        answer = await osync.preview_outbound(None, _sync())
    assert answer == {"error": "Choose who this sync runs as."}


@pytest.mark.asyncio
async def test_a_plan_error_is_answered_with_the_preview():
    async def fake_owner(db, sync):
        return SimpleNamespace(id=uuid.uuid4()), ""

    async def fake_run(db, sync, *, user_id, apply):
        return OutboundPlan(platform="opencrq", error="OpenCRQ: not reachable"), {}

    with patch.object(osync, "_owner", fake_owner), patch.object(outbound, "run_outbound", fake_run):
        answer = await osync.preview_outbound(None, _sync())
    assert answer["preview"] is True and answer["error"] == "OpenCRQ: not reachable"
