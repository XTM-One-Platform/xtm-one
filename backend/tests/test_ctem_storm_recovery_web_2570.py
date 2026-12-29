# SPDX-License-Identifier: Apache-2.0

"""The web side of the CTEM storm recovery (#2570).

* a signal-source delivery is written to the durable inbox and answered at once,
  never recorded on the request;
* the inbox drain records the rows oldest first, deletes them, retries a failing
  one and drops it after ``MAX_ATTEMPTS``;
* a CTEM case event whose case is gone is recognised, so its run is skipped at start;
* the interactive requests keep a reserve of slots of the concurrency limiter;
* a large stored view is decoded off the web event loop.
"""

from __future__ import annotations

import asyncio
import itertools
import threading
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.main import ConcurrencyLimitMiddleware
from app.services import assignment_engine as ae
from app.services.ctem.cases import inbox_drain
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.signals import signal_inbox as inbox


def test_the_signal_source_webhook_queues_instead_of_recording() -> None:
    import inspect

    from app.api.v1 import webhooks

    # #4354: the admitted delivery runs in its own function, behind the admission bound.
    receiver = inspect.getsource(webhooks.receive_signal_source_webhook)
    delivery = inspect.getsource(webhooks._receive_signal_source_delivery)
    assert "await ADMISSION.enter()" in receiver
    assert "ctem_signal_inbox.accept" in delivery
    # OpenCTI never retries a webhook: nothing on this path records inline, nothing answers
    # 429/503, the admission of #4354 included (a burst waits, never refused).
    from app.services.ctem.sources import signal_source_admission as ctem_signal_source_admission

    admission = inspect.getsource(ctem_signal_source_admission)
    assert "source_events.note_event" not in receiver.split('"""', 2)[2] + delivery
    for code in (receiver + delivery, admission):
        assert "status_code=429" not in code and "status_code=503" not in code
        assert "HTTP_429" not in code and "HTTP_503" not in code


@pytest.mark.asyncio
async def test_record_hands_a_delivery_to_its_recorders(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def listeners(
        provider: str,
        event_key: str,
        payload: Any,
        *,
        verified: bool,
        session_factory: Any = None,
        integration_id: str | None = None,
    ) -> bool:
        from app.core.database import intake_session

        assert session_factory is intake_session  # #2584: never the web pool
        assert integration_id == "i"  # #2736: the delivery's integration reaches the source filter
        calls.append(f"signal:{provider}")
        return True

    async def mark(provider, payload, *, verified):
        calls.append("mark")
        return []

    async def aev_note(event_key, payload, *, verified, integration_id=None):
        assert integration_id == "i"  # #4301: the delivery's integration reads the simulation's scenario
        calls.append("aev")
        return 0

    async def stamp(event_key, payload, *, integration_id, verified):
        calls.append("stamp")

    from app.services.ctem.cases import openaev_deliveries, source_events
    from app.services.ctem.cases import openaev_events as ctem_openaev_events
    from app.services.ctem.scoping import analyst_mark as ctem_analyst_mark

    monkeypatch.setattr(source_events, "note_event", listeners)
    monkeypatch.setattr(ctem_analyst_mark, "note_event", mark)
    monkeypatch.setattr(openaev_deliveries, "note_event", aev_note)
    monkeypatch.setattr(ctem_openaev_events, "stamp_reachability_assertion", stamp)

    assert await inbox_drain.record("opencti", "i", "create", {}, verified=True) is True
    assert calls == ["signal:opencti", "mark"]
    calls.clear()
    await inbox_drain.record("openaev", "i", "expectation", {}, verified=True)
    assert calls == ["stamp", "signal:openaev", "aev"]


_CREATED = itertools.count()


class _Row:
    def __init__(self, provider: str, attempts: int = 0) -> None:
        self.id = uuid.uuid4()
        self.provider = provider
        self.integration_id = "i"
        self.event_key = "create"
        self.payload: dict[str, Any] = {}
        self.verified = True
        self.attempts = attempts
        self.created_at = next(_CREATED)


@pytest.mark.asyncio
async def test_drain_records_deletes_retries_and_dead_letters(monkeypatch: pytest.MonkeyPatch) -> None:
    ok, failing, last = _Row("opencti"), _Row("bad"), _Row("bad", attempts=inbox.MAX_ATTEMPTS - 1)
    deleted: list[Any] = []

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return [ok, failing, last]

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, _stmt):
            return _Result()

        async def commit(self):
            return None

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", lambda: _Session())

    async def record(provider, *_args, **_kwargs):
        if provider == "bad":
            raise RuntimeError("recorder down")
        return True

    async def delete(row_id):
        deleted.append(row_id)

    dead: list[Any] = []
    retried: list[Any] = []

    async def dead_letter(row_id, _error):
        dead.append(row_id)

    async def retry(row_id, _error):
        retried.append(row_id)

    monkeypatch.setattr(inbox_drain, "record", record)
    # #4280: these deliveries name no listener; the recorded_noop pre-filter is not what this test reads.
    monkeypatch.setattr(inbox, "settles_as_noop", lambda *_a, **_k: False)
    monkeypatch.setattr(inbox, "_delete_many", lambda ids, _one=delete: asyncio.gather(*(_one(i) for i in ids)))
    monkeypatch.setattr(inbox, "_dead_letter", dead_letter)
    monkeypatch.setattr(inbox, "_retry", retry)

    counts = await inbox_drain.drain()
    assert counts == {
        "recorded": 1,
        "recorded_noop": 0,
        "retried": 1,
        "dead_lettered": 1,
        "coalesced": 0,
        "absorbed": 0,
        "deferred": 0,
    }
    # #4280: only the recorded row is deleted; the failing one stays for a retry, the last is dead-lettered.
    assert deleted == [ok.id]
    assert retried == [failing.id] and dead == [last.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        None,
        {"type": "webhook"},
        {"type": "platform_event", "object_type": "work_item", "object_id": str(uuid.uuid4())},
        {"type": "platform_event", "object_type": "ctem_case", "object_id": "not-a-uuid"},
    ],
)
async def test_only_a_ctem_case_event_is_checked_for_its_case(context: Any) -> None:
    class _NoDb:
        async def execute(self, _stmt):  # pragma: no cover - must not be reached
            raise AssertionError("no read for a delivery that is not about a CTEM case")

    assert await ae._ctem_case_gone(_NoDb(), SimpleNamespace(trigger_context=context, trigger_payload={})) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("exists", [False, True])
async def test_a_ctem_case_event_of_a_deleted_case_is_gone(monkeypatch: pytest.MonkeyPatch, exists: bool) -> None:
    from app.services.ctem.cases import cases_store as store

    case_id = uuid.uuid4()

    class _Result:
        def scalars(self):
            return self

        def all(self):
            # (id, demo) rows, as ctem_case_run_start._live_case_ids reads them (#3475).
            return [(case_id, False)] if exists else []

    class _Db:
        async def execute(self, _stmt):
            return _Result()

    async def _never_merged(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(store, "merged_into", _never_merged)
    context = {"type": "platform_event", "object_type": "ctem_case", "object_id": str(case_id)}
    run = SimpleNamespace(trigger_context=context, trigger_payload={})
    assert await ae._ctem_case_gone(_Db(), run) is not exists


def test_the_purged_case_skip_runs_before_any_model_call() -> None:
    import inspect

    source = inspect.getsource(ae.execute_assignment_run)
    assert source.index("_ctem_case_gone") < source.index("May agentic AI run here at all")


async def _call(mw: ConcurrencyLimitMiddleware, path: str, method: str = "GET") -> int:
    status: dict[str, int] = {}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]

    await mw({"type": "http", "path": path, "method": method, "headers": []}, receive, send)
    return status["code"]


@pytest.mark.asyncio
async def test_interactive_requests_keep_a_reserve_of_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.main as main

    monkeypatch.setattr(main._startup_done, "is_set", lambda: True)
    release = asyncio.Event()

    async def app(scope, receive, send):
        if scope["path"].startswith("/api/v1/agents"):
            await release.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    mw = ConcurrencyLimitMiddleware(app, limit=10)
    assert mw._reserve == 1
    held = [asyncio.create_task(_call(mw, "/api/v1/agents")) for _ in range(9)]
    for _ in range(5):
        await asyncio.sleep(0)
    # The ordinary slots are taken: a tenth ordinary request is shed ...
    assert await _call(mw, "/api/v1/agents/x") == 429
    # ... while sign-in, the settings and the case-opening switch still answer.
    assert await _call(mw, "/api/v1/auth/me") == 200
    assert await _call(mw, "/api/v1/ctem-cases/opening", "PUT") == 200
    assert await _call(mw, "/api/v1/assignments/abc", "PATCH") == 200
    release.set()
    assert set(await asyncio.gather(*held)) == {200}


def test_a_small_limit_keeps_no_reserve() -> None:
    assert ConcurrencyLimitMiddleware(None, limit=5)._reserve == 0
    assert ConcurrencyLimitMiddleware(None, limit=200)._reserve == 20


@pytest.mark.asyncio
async def test_a_large_view_is_decoded_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    view_of._decoded.clear()
    loop_thread = threading.get_ident()
    seen: list[int] = []
    original = view_of.ViewerView.from_json

    def from_json(data):
        seen.append(threading.get_ident())
        return original(data)

    monkeypatch.setattr(view_of.ViewerView, "from_json", staticmethod(from_json))
    big = view_of.ViewerView(missing=[f"p{n}" for n in range(20_000)]).to_json()
    assert len(big) >= view_of.OFF_LOOP_DECODE_BYTES
    decoded = await view_of._decode_view_off_loop(big)
    assert decoded.missing == [f"p{n}" for n in range(20_000)]
    assert seen and seen[0] != loop_thread
    # A second read of the same view is the memo, no decode at all.
    await view_of._decode_view_off_loop(big)
    assert len(seen) == 1
    # A small view is decoded on the loop, as before.
    small = view_of.ViewerView(missing=["p"]).to_json()
    await view_of._decode_view_off_loop(small)
    assert seen[-1] == loop_thread
