# SPDX-License-Identifier: Apache-2.0

"""#5223: the re-point lookup of the outbound OpenCRQ sync is a tRPC query (a GET), so its ids go in
batches sized by the encoded query string; 200 UUIDs in one call overran the ingress request line (414)."""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

import pytest

from app.services import organization_context_opencrq_outbound as crq

# More than the ~3,500 assets of the sync that met the 414.
IDS = [str(uuid.UUID(int=n)) for n in range(1, 3601)]


def test_every_batch_stays_under_the_query_budget_and_the_procedure_cap() -> None:
    batches = crq.resolve_batches(IDS)

    assert all(crq.resolve_query_length(b) <= crq.RESOLVE_QUERY_BUDGET for b in batches)
    assert all(len(b) <= crq.PUSH_BATCH for b in batches)
    # Every id asked once, in order.
    assert [i for b in batches for i in b] == IDS


def test_two_hundred_uuids_in_one_call_would_overrun_the_request_line() -> None:
    # The shape #5212 sent: about 9 KB of query string, over nginx's 8 KB header buffer.
    assert crq.resolve_query_length(IDS[: crq.PUSH_BATCH]) > 8192


def test_an_id_too_long_for_the_budget_still_goes_alone() -> None:
    long_id = "x" * 300
    batches = crq.resolve_batches(["a", long_id, "b"], budget=200)
    assert batches == [["a"], [long_id], ["b"]]


def test_no_id_no_batch() -> None:
    assert crq.resolve_batches([]) == []


@pytest.mark.asyncio
async def test_the_lookup_sends_short_queries_and_merges_every_answer() -> None:
    sent: list[int] = []

    async def fake_trpc(_base: str, _headers: Any, procedure: str, _label: str, **kwargs: Any) -> tuple[Any, None]:
        assert procedure == crq.RESOLVE_PROCEDURE
        assert not kwargs.get("mutation")
        ids = kwargs["input"]["sourceAssetIds"]
        sent.append(len(quote(json.dumps(kwargs["input"]), safe="")))
        return {"items": [{"sourceAssetId": i, "supportingAssetId": f"sa-{i}"} for i in ids]}, None

    with patch("app.integrations.providers.opencrq._common._trpc", fake_trpc):
        resolved, err = await crq._resolve_pushed("https://crq", {}, "t1", IDS)

    assert err is None
    assert resolved == {i: f"sa-{i}" for i in IDS}
    assert max(sent) <= crq.RESOLVE_QUERY_BUDGET
    assert len(sent) == len(crq.resolve_batches(IDS))
