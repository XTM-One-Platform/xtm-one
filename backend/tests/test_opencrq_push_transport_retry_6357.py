# SPDX-License-Identifier: Apache-2.0

"""#6357: a transport failure on the OpenCRQ findings push is a connection failure, retried in the run.

(a) a dropped connection that the retries clear pushes everything and records no error; (b) one they do not clear
stops the run at the failed page, which becomes the resume cursor, and counts nothing as rejected: what OpenCRQ took
is pushed; (c) OpenCRQ's own refusal is never retried and still counts the plan as rejected; (d) the tRPC error of a
call that got no response says so; (e) the outbound run of such a failure is marked transient (retry within the hour).
Pure checks: the database, the module and the clock are stubbed.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencrq._common import TrpcError
from app.services import exposure_distribution as dist
from app.services import exposure_distribution_opencrq as ev

ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
SEEN = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
REPO_KEY = "github.com:repository:42"
ASSETS: dict[str, list[dict[str, Any]]] = {
    "a-repo": [{"name": "acme/api", "category": "source_code", "cloud_resource_id": REPO_KEY, "source": "github"}],
}
CHUNKED = TrpcError(
    "Error: OpenCRQ request failed while trying to push evidence: peer closed connection without sending complete "
    "message body (incomplete chunked read)",
    None,
    None,
    transport=True,
)


def _finding(i: int) -> dict[str, Any]:
    return {
        "id": f"f{i}",
        "source_provider": "dependabot",
        "asset_key": REPO_KEY,
        "finding_key": f"CVE-2026-{i:05d}",
        "state": "open",
        "severity": "high",
        "last_seen_at": "2026-12-19T10:00:00+00:00",
        "source_link": "",
        "identity_keys": [],
    }


ROWS = [_finding(i) for i in range(1_000)]
PAGE = 250


def _pager(*_a: Any, start: Any = None, **_k: Any) -> dist.FindingPager:
    async def fetch(cursor: Any) -> tuple[list[dict[str, Any]], Any]:
        at = cursor[1] if cursor else 0
        return ROWS[at : at + PAGE], (SEEN, at + PAGE) if at + PAGE < len(ROWS) else None

    async def left(cursor: Any) -> int:
        return len(ROWS) - (cursor[1] if cursor else 0)

    return dist.FindingPager(fetch, left, budget_seconds=3600, start=start)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return waits


async def _run(monkeypatch: pytest.MonkeyPatch, answer: Any, *, start: Any = None) -> tuple[Any, dict[str, str]]:
    async def used(*_a: Any, **_k: Any) -> None:
        return None

    async def trpc(procedure: str, _label: str, body: Any) -> tuple[Any, Any]:
        if procedure != ev.EVIDENCE_PROCEDURE:
            return {"withdrawn": 0}, None
        err = answer(body)
        if err:
            return None, err
        items = [{"source": f["source"], "externalId": f["externalId"], "outcome": "created"} for f in body["findings"]]
        return {"items": items}, None

    monkeypatch.setattr(ev, "finding_pages", _pager)
    monkeypatch.setattr(ev, "_mark_used", used)
    return await ev.run_evidence(
        None,  # type: ignore[arg-type]
        organization_id=ORG,
        filters={"findings": True},
        assets=ASSETS,
        pushed_assets={"a-repo": "sa-1"},
        previous={},
        trpc=trpc,
        serves=True,
        apply=True,
        start=start,
    )


@pytest.mark.asyncio
async def test_a_dropped_connection_the_retries_clear_pushes_everything(
    monkeypatch: pytest.MonkeyPatch, _no_sleep: list[float]
) -> None:
    failures = [CHUNKED, CHUNKED]

    def answer(_body: Any) -> Any:
        return failures.pop(0) if failures else None

    plan, ids = await _run(monkeypatch, answer)
    assert plan.error == "" and plan.error_kind == "" and plan.complete
    assert len(ids) == len(ROWS) and plan.taken == len(ROWS)
    assert _no_sleep == list(ev.TRANSPORT_RETRY_DELAYS[:2])  # backoff before each new try


@pytest.mark.asyncio
async def test_a_dropped_connection_that_stays_stops_at_its_page_and_rejects_nothing(
    monkeypatch: pytest.MonkeyPatch, _no_sleep: list[float]
) -> None:
    # The third page (findings 500-749) never gets through: every try of its first batch drops.
    def answer(body: Any) -> Any:
        return CHUNKED if body["findings"][0]["externalId"] == "f500" else None

    plan, ids = await _run(monkeypatch, answer)
    assert plan.error_kind == "connection" and "incomplete chunked read" in plan.error
    assert len(_no_sleep) == len(ev.TRANSPORT_RETRY_DELAYS)
    assert plan.taken == 500 and len(ids) == 500  # the first two pages went
    # The run stopped on the failed page: it is the resume cursor, nothing after it was read, nothing withdrawn.
    assert not plan.complete and plan.withdraw == []
    assert plan.cursor == dist.encode_cursor((SEEN, 500)) and plan.waiting == 500
    stats = dist._opencrq_stats(SimpleNamespace(evidence=plan.summary(), error=plan.error), {"findings": True})
    assert stats is not None
    assert stats.rejected == 0 and stats.pushed == 500 and stats.error_kind == "connection"
    assert stats.partial and stats.resume_cursor == plan.cursor

    # The next run resumes at that page and finishes the order.
    resumed, more = await _run(monkeypatch, lambda _b: None, start=(SEEN, 500))
    assert resumed.error == "" and resumed.taken == 500 and len(more) == 500


@pytest.mark.asyncio
async def test_a_failure_on_the_first_page_resumes_from_the_head(monkeypatch: pytest.MonkeyPatch) -> None:
    plan, ids = await _run(monkeypatch, lambda _b: CHUNKED)
    assert plan.error_kind == "connection" and ids == {} and plan.taken == 0
    assert plan.cursor == "" and plan.waiting == len(ROWS) and not plan.complete


@pytest.mark.asyncio
async def test_opencrq_refusing_the_push_is_not_retried_and_counts_as_rejected(
    monkeypatch: pytest.MonkeyPatch, _no_sleep: list[float]
) -> None:
    refusal = TrpcError("Error: OpenCRQ push evidence failed: bad input", "BAD_REQUEST", 400)
    plan, _ids = await _run(monkeypatch, lambda _b: refusal)
    assert _no_sleep == [] and plan.error_kind == ""
    stats = dist._opencrq_stats(SimpleNamespace(evidence=plan.summary(), error=plan.error), {"findings": True})
    assert stats is not None and stats.rejected == plan.planned > 0 and stats.pushed == 0


def test_a_gateway_status_is_a_transport_failure_and_a_plain_string_is_not() -> None:
    assert ev.is_transport_failure(CHUNKED)
    assert ev.is_transport_failure(TrpcError("Error: OpenCRQ returned HTTP 502", None, 502))
    assert not ev.is_transport_failure(TrpcError("Error: OpenCRQ returned HTTP 500", None, 500))
    assert not ev.is_transport_failure("429 Too Many Requests")
    assert not ev.is_transport_failure(None)


def test_wrapping_twice_adds_no_retry() -> None:
    async def call(*_a: Any) -> tuple[Any, Any]:
        return None, None

    once = ev.retrying(call)
    assert ev.retrying(once) is once


@pytest.mark.asyncio
async def test_a_call_with_no_response_carries_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.opencrq import _common as crq

    async def no_response(*_a: Any, **_k: Any) -> tuple[Any, Any]:
        return None, "Error: OpenCRQ request failed while trying to push evidence: incomplete chunked read"

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(crq, "safe_request", no_response)
    monkeypatch.setattr(crq, "_refuse_unaccepted_input", nothing)
    _result, err = await crq._trpc(
        "https://crq.example",
        {},
        ev.EVIDENCE_PROCEDURE,
        "push evidence",
        input={},
        mutation=True,
        client=object(),  # type: ignore[arg-type]
    )
    assert isinstance(err, TrpcError) and err.transport and err.status is None
