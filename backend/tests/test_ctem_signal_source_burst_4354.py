# SPDX-License-Identifier: Apache-2.0

"""#4354: a signal-source webhook burst is bounded per process and never exhausts the web pool.

On ctem.one an OpenCTI notifier posted ~16,000 deliveries an hour, up to 1,200 in flight
per pod: every request read its body and waited on the web pool, the pool timed out (503,
retried by the sender) and the pod ran out of memory. The receiver now admits at most
``limit()`` deliveries at once (under half the web pool), answers the rest ``429`` with
``Retry-After`` before reading their body, and reads only a source's gate facts.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.v1 import webhooks
from app.core.config import settings
from app.services import ctem_signal_source_admission as admission


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(admission, "ADMISSION", admission.Admission())
    yield


def test_the_bound_stays_under_half_the_web_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "db_pool_size", 10)
    monkeypatch.setattr(settings, "db_max_overflow", 10)
    monkeypatch.setattr(settings, "ctem_signal_source_webhook_concurrency", 500)
    assert admission.limit() == 10
    monkeypatch.setattr(settings, "ctem_signal_source_webhook_concurrency", 0)
    assert admission.limit() == 1
    monkeypatch.setattr(settings, "ctem_signal_source_webhook_concurrency", 8)
    assert admission.limit() == 8


class _Pool:
    """The web pool as the receiver uses it: counts the sessions open at once."""

    def __init__(self) -> None:
        self.open = 0
        self.peak = 0
        self.fact_reads = 0

    def session(self) -> Any:
        pool = self

        class _Session:
            async def __aenter__(self) -> Any:
                pool.open += 1
                pool.peak = max(pool.peak, pool.open)
                await asyncio.sleep(0)
                return self

            async def __aexit__(self, *exc: object) -> None:
                pool.open -= 1

            async def execute(self, _query: Any) -> Any:
                pool.fact_reads += 1
                return SimpleNamespace(
                    first=lambda: SimpleNamespace(
                        id="i", provider="opencti", extra_config_enc="enc", enabled=True, organizations=None
                    )
                )

        return _Session()


async def _burst(monkeypatch: pytest.MonkeyPatch, deliveries: int) -> tuple[_Pool, list[Any], list[int]]:
    """*deliveries* concurrent posts to one source; the inbox write holds its connection a while."""
    pool = _Pool()
    bodies_read: list[int] = []
    integration_id, source_id = str(uuid.uuid4()), str(uuid.uuid4())

    async def accept(*_a: Any, **_kw: Any) -> None:
        async with pool.session():
            await asyncio.sleep(0.02)

    async def noop(*_a: Any, **_kw: Any) -> Any:
        return None

    async def claim(_request: Any, _body: bytes, *, scope: str) -> tuple[bool, None, None]:
        return False, None, None

    async def finalize(_key: Any, response: dict) -> dict:
        return response

    monkeypatch.setattr(webhooks, "async_session", pool.session)
    monkeypatch.setattr(webhooks.ctem_signal_inbox, "accept", accept)
    monkeypatch.setattr("app.services.ctem_signal_inbox_metrics.note_accepted", noop)
    monkeypatch.setattr(webhooks, "_signed_with_webhook_secret", lambda _enc: True)
    monkeypatch.setattr(webhooks, "_try_verify_webhook_signature", lambda *_a, **_kw: None)
    monkeypatch.setattr(webhooks, "_verify_opencti_token_header", lambda *_a, **_kw: None)
    monkeypatch.setattr(webhooks, "_claim_webhook_dedup_slot", claim)
    monkeypatch.setattr(webhooks, "_finalize_dedup", finalize)
    monkeypatch.setattr(webhooks, "_extract_event_key", lambda *_a: "update")
    monkeypatch.setattr(webhooks, "_normalize_opencti_payload", lambda _p: None)

    async def one(n: int) -> Any:
        async def body() -> bytes:
            bodies_read.append(n)
            return b'{"data": {}}'

        request = SimpleNamespace(body=body, headers={})
        response = SimpleNamespace(status_code=200)
        try:
            result = await webhooks.receive_signal_source_webhook(
                integration_id,
                source_id,
                request,  # type: ignore[arg-type]
                response,  # type: ignore[arg-type]
            )
        except HTTPException as exc:
            return exc
        return (response.status_code, result)

    results = await asyncio.gather(*(one(n) for n in range(deliveries)))
    return pool, list(results), bodies_read


async def test_a_burst_is_admitted_up_to_the_bound_and_refused_429_past_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "db_pool_size", 10)
    monkeypatch.setattr(settings, "db_max_overflow", 10)
    monkeypatch.setattr(settings, "ctem_signal_source_webhook_concurrency", 8)
    pool, results, bodies_read = await _burst(monkeypatch, 1200)

    accepted = [r for r in results if isinstance(r, tuple)]
    refused = [r for r in results if isinstance(r, HTTPException)]
    assert len(accepted) + len(refused) == 1200
    assert 1 <= len(accepted) <= 8 and all(code == 202 for code, _ in accepted)
    assert all(r.status_code == 429 and r.headers["Retry-After"] for r in refused)
    # Never more sessions at once than the bound, far under the web pool of 20.
    assert pool.peak <= 8
    # A refused delivery never read its body: memory held per refused request is O(1).
    assert len(bodies_read) == len(accepted)
    # One narrow facts read per admitted delivery, none for a refused one.
    assert pool.fact_reads == len(accepted)
    assert admission.ADMISSION.in_flight == 0


async def test_slots_come_back_after_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ctem_signal_source_webhook_concurrency", 2)

    async def failing(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("database down")

    monkeypatch.setattr(webhooks, "_receive_signal_source_delivery", failing)
    for _ in range(5):
        with pytest.raises(RuntimeError):
            await webhooks.receive_signal_source_webhook(
                str(uuid.uuid4()),
                str(uuid.uuid4()),
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
            )
    assert admission.ADMISSION.in_flight == 0


def test_the_facts_query_never_selects_the_whole_state() -> None:
    import inspect

    source = inspect.getsource(webhooks._load_signal_source_facts)
    assert "db.get(" not in source and "select(CtemSignalSource)" not in source
    assert '("paths", "third_party_event", "organizations")' in source


def test_tracking_state_feeds_tracked_named_the_same_organizations() -> None:
    orgs = {"ids": ["a"]}
    def facts(organizations: Any = None) -> admission.SourceFacts:
        return admission.SourceFacts(
            integration_id="i", provider="opencti", extra_config_enc=None, enabled=True, organizations=organizations
        )

    assert facts(orgs).tracking_state() == {"paths": {"third_party_event": {"organizations": orgs}}}
    assert facts().tracking_state() == {}
