# SPDX-License-Identifier: Apache-2.0

"""#5211 (OpenCRQ-Platform/opencrq#769): an outbound OpenCRQ run re-points the ids OpenCRQ merged away, and the
preview pages every row and names the stored targets OpenCRQ no longer holds."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.services import organization_context_opencrq_outbound as crq
from app.services import organization_context_outbound as outbound
from app.services import organization_context_sync as osync
from app.services.organization_context_outbound import OutboundPlan

# The ctem pair: the pushed copy merged into the OpenAEV host it duplicated.
MERGED = "01a26620-f144-7ac2-9273-7b458735a125"
SURVIVOR = "01a1ffdc-6264-7a63-b450-47d198cd328d"
HOST: dict[str, Any] = {
    "name": "00e80886.octi.filigran.io",
    "category": "host",
    "hostname": "00e80886.octi.filigran.io",
    "source": "openaev",
    "external_id": "aev-1",
}


def test_a_stored_id_merged_away_is_repointed_to_its_survivor() -> None:
    ids, repointed, missing = crq.repoint_stored_ids(
        {"a1": MERGED, "a2": "sa-2"}, [SURVIVOR, "sa-2"], {"a1": SURVIVOR, "a2": "sa-2"}
    )

    assert ids == {"a1": SURVIVOR, "a2": "sa-2"}
    assert repointed == [("a1", MERGED, SURVIVOR)]
    assert missing == []


def test_a_stored_id_gone_with_no_redirect_is_missing_and_matched_again_not_updated() -> None:
    ids, repointed, missing = crq.repoint_stored_ids({"a1": MERGED}, [SURVIVOR], {})
    assert ids == {} and repointed == [] and missing == [("a1", MERGED)]

    existing = [{"id": SURVIVOR, "sources": [{"source": "openaev", "sourceAssetId": "aev-1"}]}]
    plan = crq.plan_opencrq_assets_outbound({"a1": [HOST]}, ids, crq.opencrq_identity_index(existing))

    # The OpenAEV record joins it: an update of the survivor, never a create and never the id gone.
    assert plan.create == []
    assert plan.linked == [("a1", SURVIVOR)]
    assert [target for target, _name, _crit in plan.update] == [SURVIVOR]


def test_a_redirect_to_an_asset_opencrq_does_not_hold_is_not_trusted() -> None:
    ids, repointed, missing = crq.repoint_stored_ids({"a1": MERGED}, ["sa-other"], {"a1": SURVIVOR})
    assert ids == {} and repointed == [] and missing == [("a1", MERGED)]


def test_the_plan_summary_names_repointed_and_missing_targets() -> None:
    plan = OutboundPlan(platform="opencrq")
    plan.repointed = [("a1", MERGED, SURVIVOR)]
    plan.missing = [("a2", "sa-gone")]
    summary = plan.summary()
    assert summary["repointed"] == [{"asset_id": "a1", "from": MERGED, "opencrq_asset_id": SURVIVOR}]
    assert summary["missing_targets"] == [{"asset_id": "a2", "opencrq_asset_id": "sa-gone"}]


def _sync() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        section="assets",
        source="opencrq",
        direction="outbound",
        enabled=False,
        paused_reason="",
        filters={},
        outbound_ids={},
    )


@pytest.mark.asyncio
async def test_the_preview_pages_every_row() -> None:
    rows = osync.PREVIEW_PAGE + 7

    async def fake_owner(db, sync):
        return SimpleNamespace(id=uuid.uuid4()), ""

    async def fake_run(db, sync, *, user_id, apply):
        plan = OutboundPlan(platform="opencrq")
        plan.update = [(f"sa-{i}", f"host-{i}", "low") for i in range(rows)]
        return plan, {}

    with patch.object(osync, "_owner", fake_owner), patch.object(outbound, "run_outbound", fake_run):
        first = await osync.preview_outbound(None, _sync(), page=1)
        second = await osync.preview_outbound(None, _sync(), page=2)
        sampled = await osync.preview_outbound(None, _sync())

    assert first["counts"]["update"] == rows and len(first["plan"]["update"]) == osync.PREVIEW_PAGE
    assert first["next_page"] == 2 and "sampled_to" not in first
    assert len(second["plan"]["update"]) == 7 and second["next_page"] is None
    assert second["plan"]["update"][0]["opencrq_asset_id"] == f"sa-{osync.PREVIEW_PAGE}"
    assert sampled["sampled_to"] == osync.PREVIEW_SAMPLE and len(sampled["plan"]["update"]) == osync.PREVIEW_SAMPLE
