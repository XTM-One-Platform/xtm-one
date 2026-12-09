"""LearnWorlds webhooks as integration_event triggers (#4080).

The deliveries are recorded shapes of the LearnWorlds API reference
(learnworlds.dev, Webhooks, read 6 Dec 2026): ``version``, ``type``,
``trigger``, ``school_id`` and ``data``, signed with the pre-shared
``Learnworlds-Webhook-Signature: v1=<signature>`` header. No network.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers, QueryParams

from app.api.v1 import webhooks
from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.core.config import settings
from app.integrations.providers.learnworlds import webhooks as lw

SIGNATURE = "d6f1c0a2b4e84e1f9a7b3c5d2e8f4a6b"
CONFIG = {lw.SIGNATURE_FIELD: SIGNATURE}

_USER = {"id": "618e6db9cfb2226fe229d927", "email": "learner@example.com", "username": "learner"}
_COURSE = {"id": "intro-to-cti", "title": "Introduction to CTI"}

#: One recorded delivery per event the issue names (learnworlds.dev, 6 Dec 2026).
RECORDED: dict[str, dict[str, Any]] = {
    "userUpdated": {"user": _USER},
    "enrolledFreeCourse": {"user": _USER, "course": _COURSE},
    "userUnenrolledFromProduct": {"user": _USER, "product": {"id": "intro-to-cti", "type": "course"}},
    "courseCompleted": {"user": _USER, "course": _COURSE},
    "awardedCertificate": {"user": _USER, "course": _COURSE, "certificate": {"id": "cert-1", "score": 92}},
    "paymentCreated": {"user": _USER, "payment": {"id": "pay-1", "price": 49, "currency": "EUR"}},
}


def _delivery(event_type: str) -> dict[str, Any]:
    return {
        "version": 2,
        "type": event_type,
        "trigger": "test",
        "school_id": "school-1",
        "data": RECORDED[event_type],
    }


# --- the module -------------------------------------------------------------------------------


def test_trigger_event_keys_are_prefixed_and_unique() -> None:
    assert lw.trigger_event("enrolledFreeCourse") == "learnworlds_enrolled_free_course"
    assert lw.trigger_event("courseCompleted") == "learnworlds_course_completed"
    assert lw.trigger_event("userUnenrolledFromProduct") == "learnworlds_user_unenrolled_from_product"
    assert len(set(lw.TRIGGER_EVENTS.values())) == len(lw.EVENT_TYPES)
    assert all(key.startswith("learnworlds_") for key in lw.TRIGGER_EVENTS.values())


@pytest.mark.parametrize("event_type", sorted(RECORDED))
def test_every_recorded_delivery_is_recognised(event_type: str) -> None:
    payload = _delivery(event_type)
    assert lw.is_delivery(payload)
    assert lw.trigger_event(payload["type"]) in lw.TRIGGER_EVENTS.values()


def test_what_is_not_a_delivery() -> None:
    assert not lw.is_delivery(["not", "an", "object"])
    assert not lw.is_delivery({**_delivery("courseCompleted"), "type": "somethingElse"})
    assert not lw.is_delivery({**_delivery("courseCompleted"), "school_id": None})
    assert not lw.is_delivery({**_delivery("courseCompleted"), "data": "x"})


def test_the_signature_is_compared_in_full_with_or_without_its_prefix() -> None:
    assert lw.signature_matches(f"v1={SIGNATURE}", SIGNATURE)
    assert lw.signature_matches(SIGNATURE, f"v1={SIGNATURE}")
    assert lw.signature_matches(f"V1={SIGNATURE}", SIGNATURE)
    for presented in (None, "", "v1=", f"v1={SIGNATURE}x", f"v1={SIGNATURE[:-1]}"):
        assert not lw.signature_matches(presented, SIGNATURE)
    assert not lw.signature_matches(f"v1={SIGNATURE}", "")
    assert not lw.signature_matches(f"v1={SIGNATURE}", "v1=")


# --- the catalog ------------------------------------------------------------------------------


def test_the_catalog_declares_every_event_and_the_signature_field() -> None:
    entry = cast(dict[str, Any], PROVIDER_CATALOG["learnworlds"])
    available = cast(list[dict[str, Any]], entry["available_events"])
    assert [e["event"] for e in available] == list(lw.TRIGGER_EVENTS.values())
    assert all(e["mechanism"] == "webhook" and "type" in e["filter_keys"] for e in available)
    assert lw.SIGNATURE_FIELD in entry["extra_fields"]
    assert any("Settings > Developers > Webhooks" in step for step in entry["setup_guide"]["steps"])
    # Test Connection is unchanged: the credential fields are the provider's.
    assert entry["fields"] == ["api_key"]
    # Each assignment shows its own webhook URL (TriggerCard reads this flag).
    assert entry["supports_assignment_webhooks"] is True


# --- the receiver -----------------------------------------------------------------------------


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar_one(self) -> Any:
        return self._rows[0]

    def scalars(self) -> SimpleNamespace:
        return SimpleNamespace(all=lambda: list(self._rows))

    def all(self) -> list[Any]:
        return list(self._rows)


class _Request(SimpleNamespace):
    async def body(self) -> bytes:
        return cast(bytes, self._body)


def _request(payload: dict[str, Any], headers: dict[str, str] | None = None) -> _Request:
    return _Request(
        headers=Headers({"Content-Type": "application/json", **(headers or {})}),
        query_params=QueryParams(""),
        _body=json.dumps(payload).encode(),
        method="POST",
        url="https://xtm.example/api/hooks/integrations/x",
        client=SimpleNamespace(host="203.0.113.7"),
    )


def _serve(monkeypatch: pytest.MonkeyPatch, config: dict[str, Any] | None, event: str) -> tuple[Any, AsyncMock]:
    integration = SimpleNamespace(
        id=uuid.uuid4(), provider="learnworlds", extra_config_enc="enc" if config is not None else None
    )
    agent = SimpleNamespace(id=uuid.uuid4(), name="Academy", enabled=True, user_id=None, integration_bindings={})
    wf = SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=agent.id,
        user_id=None,
        is_company_managed=False,
        name="Welcome new learners",
        enabled=True,
        trigger_type="integration_event",
        trigger_config={"provider": "learnworlds", "event": event},
        ignore_self_triggered_events=False,
    )

    class _DB:
        async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _Result:
            text = str(stmt)
            if "FROM agents" in text and "AS unreadable" in text:
                return _Result([(agent, False)])
            if "FROM agents" in text:
                return _Result([agent])
            if "FROM assignments" in text:
                return _Result([wf])
            return _Result([integration])

        async def commit(self) -> None:
            return None

    class _Ctx:
        async def __aenter__(self) -> _DB:
            return _DB()

        async def __aexit__(self, *args: object) -> bool:
            return False

    monkeypatch.setattr(webhooks, "async_session", lambda: _Ctx())
    monkeypatch.setattr(webhooks, "_read_webhook_config", lambda _enc, *, context: dict(config or {}))
    monkeypatch.setattr(webhooks, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(webhooks, "_claim_webhook_dedup_slot", AsyncMock(return_value=(False, None, None)))
    monkeypatch.setattr(webhooks, "_try_verify_webhook_signature", lambda *a, **kw: None)
    monkeypatch.setattr(webhooks, "_clear_direct_webhook_drift_state", AsyncMock())
    monkeypatch.setattr(settings, "assignment_queue_enabled", False)
    trigger = AsyncMock(return_value="run-1")
    monkeypatch.setattr(webhooks, "trigger_assignment", trigger)
    return integration, trigger


def _refusals(reason: str) -> float:
    return float(lw.refused_deliveries.labels(reason=reason)._value.get())


@pytest.mark.parametrize("event_type", sorted(RECORDED))
async def test_a_signed_delivery_creates_one_run_of_the_bound_assignment(
    monkeypatch: pytest.MonkeyPatch, event_type: str
) -> None:
    integration, trigger = _serve(monkeypatch, CONFIG, lw.TRIGGER_EVENTS[event_type])
    await webhooks.receive_integration_webhook(
        str(integration.id),
        cast(Any, _request(_delivery(event_type), {lw.SIGNATURE_HEADER: f"v1={SIGNATURE}"})),
    )
    assert trigger.await_count == 1


async def test_a_delivery_of_another_event_runs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    integration, trigger = _serve(monkeypatch, CONFIG, lw.TRIGGER_EVENTS["courseCompleted"])
    await webhooks.receive_integration_webhook(
        str(integration.id),
        cast(Any, _request(_delivery("paymentCreated"), {lw.SIGNATURE_HEADER: f"v1={SIGNATURE}"})),
    )
    assert trigger.await_count == 0


@pytest.mark.parametrize(
    ("config", "headers", "reason"),
    [
        (None, {lw.SIGNATURE_HEADER: f"v1={SIGNATURE}"}, "not_configured"),
        ({"client_id": "c"}, {lw.SIGNATURE_HEADER: f"v1={SIGNATURE}"}, "not_configured"),
        (CONFIG, {}, "missing"),
        (CONFIG, {lw.SIGNATURE_HEADER: "v1=wrong"}, "mismatch"),
        (CONFIG, {"X-Webhook-Token": SIGNATURE}, "missing"),
    ],
)
async def test_an_unsigned_or_wrongly_signed_delivery_is_refused_and_counted(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any] | None, headers: dict[str, str], reason: str
) -> None:
    integration, trigger = _serve(monkeypatch, config, lw.TRIGGER_EVENTS["courseCompleted"])
    before = _refusals(reason)
    with pytest.raises(HTTPException) as refused:
        await webhooks.receive_integration_webhook(
            str(integration.id), cast(Any, _request(_delivery("courseCompleted"), headers))
        )
    assert refused.value.status_code == 401
    assert _refusals(reason) == before + 1
    assert trigger.await_count == 0


@pytest.mark.parametrize(
    ("config", "headers", "reason"),
    [
        (None, {lw.SIGNATURE_HEADER: f"v1={SIGNATURE}"}, "not_configured"),
        (CONFIG, {}, "missing"),
        (CONFIG, {lw.SIGNATURE_HEADER: "v1=wrong"}, "mismatch"),
    ],
)
async def test_the_per_assignment_url_refuses_and_counts_an_unsigned_delivery(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any] | None, headers: dict[str, str], reason: str
) -> None:
    integration, trigger = _serve(monkeypatch, config, lw.TRIGGER_EVENTS["courseCompleted"])
    before = _refusals(reason)
    with pytest.raises(HTTPException) as refused:
        await webhooks.receive_assignment_webhook(
            str(integration.id), str(uuid.uuid4()), cast(Any, _request(_delivery("courseCompleted"), headers))
        )
    assert refused.value.status_code == 401
    assert _refusals(reason) == before + 1
    assert trigger.await_count == 0


# --- the assignment page ----------------------------------------------------------------------


def test_an_integration_event_assignment_answers_its_own_webhook_url() -> None:
    """The Trigger card shows the per-assignment URL only when the API answers it."""
    from datetime import UTC, datetime

    from app.api.v1 import assignments as assignments_api
    from app.models.assignment import Assignment
    from app.models.user import User

    integration_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    user = User(id=uuid.uuid4(), email="lw@test.local", full_name="LW", hashed_password="x")
    assignment = Assignment(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        user_id=user.id,
        name="Course completed",
        trigger_type="integration_event",
        trigger_config={
            "provider": "learnworlds",
            "event": lw.TRIGGER_EVENTS["courseCompleted"],
            "integration_id": integration_id,
        },
        prompt="Go.",
        is_company_managed=False,
        run_as_all_users=False,
        hide_runs=False,
        use_knowledge_bases=False,
        write_knowledge_base_enabled=False,
        ai_label=True,
        notify_on_complete=False,
        show_in_digest=False,
        timeout_seconds=300,
        ignore_self_triggered_events=False,
        retry_on_failure=False,
        max_retries=3,
        dry_run=False,
        enabled=True,
        execution_count=0,
        created_at=now,
        updated_at=now,
    )
    response = assignments_api._to_response(assignment, user=user)
    assert response.webhook_url == (
        f"{settings.base_url}/api/hooks/integrations/{integration_id}/assignments/{assignment.id}"
    )
    assert "learnworlds" in assignments_api._PROVIDERS_WITH_ASSIGNMENT_WEBHOOKS
