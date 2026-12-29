# SPDX-License-Identifier: Apache-2.0

"""The pages of one Cases list read share one case and view read (#4166, umbrella #4152).

The Cases list reads every page of a read at once (``readAllCtemCases``): on ctem.one each page
re-read every case, the viewer's view and every summary, 3 to 5 reads of 0.9 to 2.7 s at the
same second per page load. The pages in flight together now share one read; each keeps its own
rows. Deterministic: the store and view reads are counted, never timed (skill s.17).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest

from app.api.v1 import ctem_cases as api_module
from app.models.ctem_case import CtemCaseIssue
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from tests.test_ctem_cases_api import _case, api  # noqa: F401  (the shared fixture)


@pytest.fixture
def many(api, monkeypatch):  # noqa: F811
    """Five cases the caller sees, a store read that yields once so the pages overlap, reads counted."""
    cases = [_case(title=f"Upgrade product {n}") for n in range(5)]
    pairs = [(c, [CtemCaseIssue(case_id=c.id, source="opencti", external_id="vuln--1", open=True)]) for c in cases]
    api.reads = {"cases": 0, "view": 0}
    gate = asyncio.Event()

    async def _list(_db, *, organization_id, vertical, **_options):
        api.reads["cases"] += 1
        await gate.wait()
        return list(pairs)

    real_viewer = view_of.viewer_view

    async def _viewer(*args, **kwargs):
        api.reads["view"] += 1
        return await real_viewer(*args, **kwargs)

    real_shared = api_module._shared_list_read
    api.entered = 0

    async def _shared(filters: api_module._ListFilters, **options: bool) -> api_module._ListRead:
        # Counted before the shared lookup, which runs in the same step: a page counted here is in
        # flight on the read, whatever the runner's speed (#4167 queue run: a fixed number of loop
        # steps let the second page arrive after the first read ended on a slower runner).
        api.entered += 1
        return await real_shared(filters, **options)

    monkeypatch.setattr(store, "list_cases", _list)
    monkeypatch.setattr(view_of, "viewer_view", _viewer)
    monkeypatch.setattr(api_module, "_shared_list_read", _shared)
    api.gate = gate
    return api


async def _pages(seen, params: list[dict]) -> list[httpx.Response]:
    async with seen.client as client:
        calls = [asyncio.create_task(client.get("/api/v1/ctem-cases", params=p)) for p in params]
        # Every page is in flight before the store answers: they overlap as the browser's do.
        # Waited on the pages themselves, never on a count of loop steps: the request's own
        # database awaits run in threads a step count does not bound.
        async with asyncio.timeout(30):
            while seen.entered < len(params):
                await asyncio.sleep(0.01)
        seen.gate.set()
        return list(await asyncio.gather(*calls))


async def test_the_pages_of_one_read_share_one_case_and_view_read(many):
    answers = await _pages(many, [{"limit": 2, "offset": 0}, {"limit": 2, "offset": 2}, {"limit": 2, "offset": 4}])
    assert [r.status_code for r in answers] == [200, 200, 200]
    assert many.reads == {"cases": 1, "view": 1}
    titles = [c["title"] for r in answers for c in r.json()["cases"]]
    assert sorted(titles) == sorted(f"Upgrade product {n}" for n in range(5))
    assert len(titles) == len(set(titles)) == 5
    # Every page carries the counts of the whole read.
    assert all(r.json()["counts"]["new"] == 5 for r in answers)
    assert not api_module._list_reads


async def test_another_filter_is_another_read(many):
    answers = await _pages(many, [{"limit": 2}, {"limit": 2, "priority": "low"}])
    assert [r.status_code for r in answers] == [200, 200]
    assert many.reads["cases"] == 2


async def test_a_read_after_the_last_one_ended_reads_again(many):
    many.gate.set()
    api_module._ended_list_reads.clear()
    async with many.client as client:
        first = await client.get("/api/v1/ctem-cases")
        second = await client.get("/api/v1/ctem-cases")
    assert first.status_code == second.status_code == 200
    # A change committed between two page loads is never answered from the earlier read.
    assert many.reads["cases"] == 2


async def test_the_next_pages_reuse_the_read_their_first_page_ended(many: Any) -> None:
    """#4671: pages 2..N arrive once page 1 ended; they reuse its read for a few seconds."""
    many.gate.set()
    api_module._ended_list_reads.clear()
    async with many.client as client:
        first = await client.get("/api/v1/ctem-cases", params={"limit": 2, "offset": 0})
        second = await client.get("/api/v1/ctem-cases", params={"limit": 2, "offset": 2})
        third = await client.get("/api/v1/ctem-cases", params={"limit": 2, "offset": 4})
    assert [r.status_code for r in (first, second, third)] == [200, 200, 200]
    assert many.reads == {"cases": 1, "view": 1}
    titles = [c["title"] for r in (first, second, third) for c in r.json()["cases"]]
    assert sorted(titles) == sorted(f"Upgrade product {n}" for n in range(5))


async def test_a_continuation_after_the_window_reads_again(many: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    many.gate.set()
    api_module._ended_list_reads.clear()
    clock = {"now": 1000.0}
    monkeypatch.setattr(api_module, "_continuation_clock", lambda: clock["now"])
    async with many.client as client:
        await client.get("/api/v1/ctem-cases", params={"limit": 2, "offset": 0})
        clock["now"] += api_module.CONTINUATION_SECONDS + 0.1
        await client.get("/api/v1/ctem-cases", params={"limit": 2, "offset": 2})
    assert many.reads["cases"] == 2
    # Expired reads are dropped, never kept per viewer.
    assert len(api_module._ended_list_reads) == 1


async def test_a_page_owns_its_rows(many):
    """The per-page phases write on the rows; a second page never sees the first one's writes."""
    answers = await _pages(many, [{"limit": 5, "offset": 0}, {"limit": 5, "offset": 0}])
    one, two = (r.json()["cases"] for r in answers)
    assert one == two
    assert many.reads["cases"] == 1
    assert uuid.UUID(one[0]["id"])
