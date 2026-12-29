"""Flows a connected platform calls: ``/api/v1/platform/flows`` (#4749).

A flow with a ``trigger.platform`` node is offered to a connected platform (an
OpenCTI playbook step) once active. These tests pin which flows are listed,
what a run receives, the wait and its timeout, what the platform reads back,
and the refusals that start nothing.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1 import flow_platform as routes
from app.services import flow_platform

# Imported at collection, not first inside a test: the routes import it lazily,
# and a first import while a test patches ``flow_runner.create_flow_run`` binds
# the patch into it for the rest of the session (tests run in random order).
from app.services import flow_triggers as _imported_at_collection  # noqa: F401
from app.services.flow_catalog import NODE_KINDS, PLATFORM_TRIGGER_KIND

_FLOW_ID = uuid.UUID("00000000-0000-0000-0000-0000000f1047")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-00000000a11c")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000004a1")

_BUNDLE = {
    "type": "bundle",
    "id": "bundle--4f0b1d3c-0000-4000-8000-000000000001",
    "objects": [{"type": "indicator", "id": "indicator--00000000-0000-4000-8000-000000000001"}],
}

_PLATFORM_NODE = {"id": "entry", "kind": PLATFORM_TRIGGER_KIND, "config": {"description": "Re-checks indicators."}}


def _flow(*, nodes: list[dict] | None = None, **overrides) -> SimpleNamespace:
    defaults: dict[str, Any] = dict(
        id=_FLOW_ID,
        name="Decay batch",
        description="The flow's own description.",
        status="active",
        graph={"nodes": nodes if nodes is not None else [_PLATFORM_NODE], "edges": []},
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _user() -> SimpleNamespace:
    return SimpleNamespace(id=_USER_ID, is_admin=False)


class _FakeDb:
    """The reads the service makes once the flow is picked: the run's status and row."""

    def __init__(self, *, statuses: list[str] | None = None, run: Any = None) -> None:
        self.statuses = list(statuses or [])
        self.run = run
        self.commits = 0

    async def get(self, _model: Any, _ident: Any, **_kw: Any) -> Any:
        return self.run

    async def scalar(self, _stmt: Any) -> Any:
        return self.statuses.pop(0) if self.statuses else self.run.status

    async def commit(self) -> None:
        self.commits += 1


def _patch(monkeypatch, *, flows: list[Any], output: str = '{"type": "bundle", "objects": []}') -> dict[str, Any]:
    seen: dict[str, Any] = {"stopped": False}

    async def _visible(_db, _user, *, is_admin, flow_id=None):
        seen["is_admin"] = is_admin
        return [f for f in flows if flow_id is None or f.id == flow_id]

    async def _create_flow_run(_db, flow, **kwargs):
        seen["create"] = kwargs
        return SimpleNamespace(id=_RUN_ID, status="queued")

    async def _final_step_output(_db, run_id):
        seen["output_of"] = run_id
        return output

    async def _stop_flow_run(_db, run, **_kw):
        seen["stopped"] = True
        return True

    monkeypatch.setattr(flow_platform, "_visible_active_flows", _visible)
    monkeypatch.setattr("app.services.flow_runner.create_flow_run", _create_flow_run)
    monkeypatch.setattr("app.services.flow_runner.final_step_output", _final_step_output)
    monkeypatch.setattr("app.services.flow_runner.stop_flow_run", _stop_flow_run)
    monkeypatch.setattr("app.core.database.release_db_connection_before_loop", AsyncMock())
    monkeypatch.setattr(flow_platform, "POLL_SECONDS", 0)
    return seen


def test_the_platform_trigger_is_a_node_kind_with_the_document_it_receives():
    kind = next(k for k in NODE_KINDS if k.kind == PLATFORM_TRIGGER_KIND)
    assert {v.name for v in kind.output_variables} >= {"document", "instructions", "platform"}
    assert kind.requires_ai is False


@pytest.mark.asyncio
async def test_only_flows_with_a_platform_trigger_are_listed(monkeypatch):
    manual = _flow(id=uuid.UUID(int=2), nodes=[{"id": "t", "kind": "trigger.manual", "config": {}}])
    seen = _patch(monkeypatch, flows=[_flow(), manual])

    flows = await flow_platform.callable_flows(SimpleNamespace(), _user())  # type: ignore[arg-type]

    assert [f.flow.id for f in flows] == [_FLOW_ID]
    assert flows[0].description == "Re-checks indicators."
    # A picker: three-tier for an administrator too.
    assert seen["is_admin"] is False


@pytest.mark.asyncio
async def test_a_flow_without_its_own_description_is_listed_with_the_flows(monkeypatch):
    node = {**_PLATFORM_NODE, "config": {}}
    _patch(monkeypatch, flows=[_flow(nodes=[node])])

    flows = await flow_platform.callable_flows(SimpleNamespace(), _user())  # type: ignore[arg-type]

    assert flows[0].description == "The flow's own description."


@pytest.mark.asyncio
async def test_a_run_receives_the_document_and_instructions_from_its_platform_trigger(monkeypatch):
    seen = _patch(monkeypatch, flows=[_flow()])
    target = await flow_platform.get_callable_flow(SimpleNamespace(), _user(), str(_FLOW_ID))  # type: ignore[arg-type]

    await flow_platform.start_platform_flow(  # type: ignore[arg-type]
        SimpleNamespace(), _user(), target, document=_BUNDLE, instructions="Re-check.", platform="opencti"
    )

    create = seen["create"]
    assert create["trigger_type"] == "platform"
    assert create["trigger_payload"] == {"document": _BUNDLE, "instructions": "Re-check.", "platform": "opencti"}
    assert create["trigger_context"]["trigger_node_id"] == "entry"
    assert create["trigger_context"]["platform"] == "opencti"
    assert create["user_id"] == _USER_ID


@pytest.mark.parametrize(
    ("flows", "flow_id", "status_code"),
    [
        ([], str(_FLOW_ID), 404),
        ([_flow()], "not-a-uuid", 404),
        ([_flow(nodes=[{"id": "t", "kind": "trigger.manual", "config": {}}])], str(_FLOW_ID), 422),
    ],
)
@pytest.mark.asyncio
async def test_a_flow_a_platform_cannot_call_is_refused(monkeypatch, flows, flow_id, status_code):
    _patch(monkeypatch, flows=flows)

    with pytest.raises(flow_platform.FlowPlatformError) as caught:
        await flow_platform.get_callable_flow(SimpleNamespace(), _user(), flow_id)  # type: ignore[arg-type]

    assert caught.value.status_code == status_code


@pytest.mark.asyncio
async def test_a_deactivated_owner_refuses_the_run(monkeypatch):
    from app.services.assignment_pause import FlowOwnerDeactivatedError

    _patch(monkeypatch, flows=[_flow()])

    async def _refused(_db, flow, **_kw):
        raise FlowOwnerDeactivatedError(flow)

    monkeypatch.setattr("app.services.flow_runner.create_flow_run", _refused)
    target = flow_platform.CallableFlow(flow=_flow(), entry=_PLATFORM_NODE)  # type: ignore[arg-type]

    with pytest.raises(flow_platform.FlowPlatformError) as caught:
        await flow_platform.start_platform_flow(  # type: ignore[arg-type]
            SimpleNamespace(), _user(), target, document=None, instructions="", platform="opencti"
        )

    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_a_completed_run_answers_its_output_uncut(monkeypatch):
    output = '{"type": "bundle", "objects": []}' + " " * 5000
    seen = _patch(monkeypatch, flows=[_flow()], output=output)
    db = _FakeDb(
        statuses=["running", "completed"], run=SimpleNamespace(status="completed", error=None, flow_id=_FLOW_ID)
    )

    await flow_platform.wait_for_run(db, _RUN_ID, 30)  # type: ignore[arg-type]
    result = await flow_platform.run_result(db, _RUN_ID)  # type: ignore[arg-type]

    assert result["status"] == "completed"
    assert result["output"] == output
    assert result["error"] is None
    assert seen["stopped"] is False


@pytest.mark.asyncio
async def test_a_run_past_the_timeout_is_stopped(monkeypatch):
    seen = _patch(monkeypatch, flows=[_flow()])
    ticks = [0.0]

    def _monotonic() -> float:
        # The deadline is read first; every later read is past it.
        now = ticks[0]
        ticks[0] = 100.0
        return now

    monkeypatch.setattr(flow_platform, "time", SimpleNamespace(monotonic=_monotonic))
    run = SimpleNamespace(status="running", error=None, flow_id=_FLOW_ID)
    db = _FakeDb(statuses=["running", "running"], run=run)

    await flow_platform.wait_for_run(db, _RUN_ID, 10)  # type: ignore[arg-type]

    assert seen["stopped"] is True
    assert "waited 10 seconds" in run.error
    assert db.commits == 1


@pytest.mark.parametrize(
    ("run", "output", "error"),
    [
        (SimpleNamespace(status="failed", error="node 'Decide' failed", flow_id=_FLOW_ID), "x", "node 'Decide' failed"),
        (SimpleNamespace(status="cancelled", error=None, flow_id=_FLOW_ID), "x", "The run ended cancelled."),
        (SimpleNamespace(status="completed", error=None, flow_id=_FLOW_ID), "  ", "The run completed with no output."),
    ],
)
@pytest.mark.asyncio
async def test_a_run_with_no_output_says_why(monkeypatch, run, output, error):
    _patch(monkeypatch, flows=[_flow()], output=output)

    result = await flow_platform.run_result(_FakeDb(run=run), _RUN_ID)  # type: ignore[arg-type]

    assert result["output"] is None
    assert result["error"] == error


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(None, flow_platform.DEFAULT_TIMEOUT_SECONDS), (1, flow_platform.MIN_TIMEOUT_SECONDS), (10**9, None)],
)
def test_the_timeout_is_kept_within_the_flow_run_deadline(seconds, expected):
    assert flow_platform.clamp_timeout(seconds) == (expected or flow_platform.max_timeout_seconds())


# ── Routes ──────────────────────────────────────────────────────────────


def _request(product: str | None = "opencti") -> SimpleNamespace:
    headers = {"x-platform-product": product} if product else {}
    return SimpleNamespace(headers=headers, client=None)


def _patch_route(monkeypatch, *, ai_enabled: bool = True, requires_ai: bool = False) -> None:
    monkeypatch.setattr(routes, "log_audit", AsyncMock())
    monkeypatch.setattr("app.services.orchestration_engine.notify_orchestration_wake", AsyncMock())
    monkeypatch.setattr("app.services.ai_state.is_ai_enabled", AsyncMock(return_value=ai_enabled))
    monkeypatch.setattr("app.services.flow_triggers.flow_requires_ai", AsyncMock(return_value=requires_ai))


@pytest.mark.asyncio
async def test_the_route_lists_the_callable_flows(monkeypatch):
    _patch(monkeypatch, flows=[_flow()])

    answer = await routes.list_platform_flows(db=SimpleNamespace(), user=_user())  # type: ignore[arg-type]

    assert [f.model_dump() for f in answer.flows] == [
        {"id": str(_FLOW_ID), "name": "Decay batch", "description": "Re-checks indicators."}
    ]


@pytest.mark.asyncio
async def test_the_route_runs_and_answers_the_output(monkeypatch):
    seen = _patch(monkeypatch, flows=[_flow()])
    _patch_route(monkeypatch)
    db = _FakeDb(statuses=["completed"], run=SimpleNamespace(status="completed", error=None, flow_id=_FLOW_ID))
    body = routes.PlatformFlowRunRequest(document=_BUNDLE, instructions="  Re-check.  ")

    answer = await routes.run_platform_flow(str(_FLOW_ID), body, _request(), db=db, user=_user())  # type: ignore[arg-type]

    assert answer.status == "completed"
    assert answer.output == '{"type": "bundle", "objects": []}'
    assert seen["create"]["trigger_payload"]["instructions"] == "Re-check."
    assert seen["create"]["trigger_payload"]["platform"] == "opencti"
    assert db.commits == 1


@pytest.mark.asyncio
async def test_the_route_answers_202_without_waiting(monkeypatch):
    seen = _patch(monkeypatch, flows=[_flow()])
    _patch_route(monkeypatch)
    body = routes.PlatformFlowRunRequest(document=_BUNDLE, wait=False)

    answer = await routes.run_platform_flow(str(_FLOW_ID), body, _request(None), db=_FakeDb(), user=_user())  # type: ignore[arg-type]

    assert answer.status_code == 202
    assert str(_RUN_ID).encode() in answer.body
    assert seen["create"]["trigger_payload"]["platform"] == "unknown"
    assert "output_of" not in seen


@pytest.mark.asyncio
async def test_the_route_refuses_a_flow_that_needs_a_model_while_ai_is_off(monkeypatch):
    seen = _patch(monkeypatch, flows=[_flow()])
    _patch_route(monkeypatch, ai_enabled=False, requires_ai=True)

    with pytest.raises(HTTPException):
        await routes.run_platform_flow(  # type: ignore[arg-type]
            str(_FLOW_ID), routes.PlatformFlowRunRequest(), _request(), db=_FakeDb(), user=_user()
        )

    assert "create" not in seen


@pytest.mark.asyncio
async def test_the_route_turns_a_refusal_into_its_status(monkeypatch):
    _patch(monkeypatch, flows=[])
    _patch_route(monkeypatch)

    with pytest.raises(HTTPException) as caught:
        await routes.run_platform_flow(  # type: ignore[arg-type]
            str(_FLOW_ID), routes.PlatformFlowRunRequest(), _request(), db=_FakeDb(), user=_user()
        )

    assert caught.value.status_code == 404


# ── Callback: the run's end posted back to the platform ────────────────


_TOKEN = "one-time-token-0123456789abcdef"


def _platform_user(issuer: str | None = "https://opencti.example") -> SimpleNamespace:
    return SimpleNamespace(id=_USER_ID, is_admin=False, platform_issuer=issuer)


@pytest.mark.asyncio
async def test_a_callback_answers_202_and_keeps_the_token_sealed(monkeypatch):
    from app.core.security import decrypt_value

    seen = _patch(monkeypatch, flows=[_flow()])
    _patch_route(monkeypatch)
    body = routes.PlatformFlowRunRequest(
        document=_BUNDLE, callback={"path": "/playbook/xtm-one-flow/callback", "token": _TOKEN}
    )

    answer = await routes.run_platform_flow(  # type: ignore[arg-type]
        str(_FLOW_ID), body, _request(), db=_FakeDb(), user=_platform_user()
    )

    assert answer.status_code == 202
    callback = seen["create"]["trigger_context"]["callback"]
    assert callback["issuer"] == "https://opencti.example"
    assert callback["path"] == "/playbook/xtm-one-flow/callback"
    assert _TOKEN not in str(seen["create"])
    assert decrypt_value(callback["token"]) == _TOKEN
    assert "output_of" not in seen


@pytest.mark.parametrize(
    ("issuer", "path"),
    [
        (None, "/playbook/callback"),
        ("https://opencti.example", "https://elsewhere.example/hook"),
        ("https://opencti.example", "//elsewhere.example/hook"),
        ("https://opencti.example", "/playbook/../admin"),
        ("https://opencti.example", "/playbook/callback?x=1"),
        ("https://opencti.example", "playbook/callback"),
    ],
)
@pytest.mark.asyncio
async def test_a_callback_is_refused_off_a_platform_call_or_off_a_plain_path(monkeypatch, issuer, path):
    _patch(monkeypatch, flows=[_flow()])
    _patch_route(monkeypatch)
    body = routes.PlatformFlowRunRequest(document=_BUNDLE, callback={"path": path, "token": _TOKEN})

    with pytest.raises(HTTPException) as caught:
        await routes.run_platform_flow(  # type: ignore[arg-type]
            str(_FLOW_ID), body, _request(), db=_FakeDb(), user=_platform_user(issuer)
        )

    assert caught.value.status_code == 422


class _NestedDb:
    def begin_nested(self):
        db = self

        class _Savepoint:
            async def __aenter__(self):
                return db

            async def __aexit__(self, *exc):
                return False

        return _Savepoint()


@pytest.mark.parametrize(
    ("trigger_type", "context", "queued"),
    [
        ("platform", {"callback": {"issuer": "i", "path": "/p", "token": "t"}}, True),
        ("platform", {}, False),
        ("manual", {"callback": {"issuer": "i", "path": "/p", "token": "t"}}, False),
    ],
)
@pytest.mark.asyncio
async def test_only_a_platform_run_with_a_callback_queues_its_delivery(monkeypatch, trigger_type, context, queued):
    created: list[dict[str, Any]] = []

    async def _create_execution(_db, **kwargs):
        created.append(kwargs)

    monkeypatch.setattr("app.services.orchestration_engine.create_execution", _create_execution)
    run = SimpleNamespace(id=_RUN_ID, trigger_type=trigger_type, trigger_context=context)

    await flow_platform.queue_platform_callback(_NestedDb(), run)  # type: ignore[arg-type]

    if not queued:
        assert created == []
        return
    [execution] = created
    assert execution["adapter"] == flow_platform.CALLBACK_ADAPTER
    # Not ``run_id``: cancelling the run's executions must not cancel its delivery.
    assert execution["payload"] == {"flow_run_id": str(_RUN_ID)}
    assert execution["dedup_key"] == f"{flow_platform.CALLBACK_ADAPTER}:{_RUN_ID}"


def _callback_run(status: str, error: str | None = None) -> SimpleNamespace:
    from app.core.security import encrypt_value

    return SimpleNamespace(
        id=_RUN_ID,
        flow_id=_FLOW_ID,
        status=status,
        error=error,
        trigger_type="platform",
        trigger_payload={"document": _BUNDLE},
        trigger_context={
            "callback": {
                "issuer": "https://opencti.example",
                "path": "/playbook/xtm-one-flow/callback",
                "token": encrypt_value(_TOKEN),
            }
        },
    )


def _patch_delivery(monkeypatch, *, answer: Any, registered: bool = True) -> list[Any]:
    import httpx

    from app.core.platform_identity import RegisteredPlatform

    sent: list[Any] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(_handler), **kw))
    platform = RegisteredPlatform(
        platform_identifier="opencti-1",
        platform_url="https://opencti.example",
        api_url="http://opencti:8080",
    )
    monkeypatch.setattr(
        "app.core.platform_identity.platform_for_issuer",
        AsyncMock(return_value=platform if registered else None),
    )
    return sent


@pytest.mark.asyncio
async def test_a_completed_run_posts_its_output_with_the_token_to_the_registered_platform(monkeypatch):
    import json

    _patch(monkeypatch, flows=[_flow()], output='{"type": "bundle", "objects": []}')
    sent = _patch_delivery(monkeypatch, answer=200)

    delivery = await flow_platform.deliver_callback(_FakeDb(run=_callback_run("completed")), _RUN_ID)  # type: ignore[arg-type]

    assert delivery.outcome == "delivered"
    [request] = sent
    # Where the registration reaches the platform, never a URL the caller sent.
    assert str(request.url) == "http://opencti:8080/playbook/xtm-one-flow/callback"
    body = json.loads(request.content)
    assert body["token"] == _TOKEN
    assert body["status"] == "completed"
    assert body["output"] == '{"type": "bundle", "objects": []}'
    assert body["document"] == _BUNDLE


@pytest.mark.asyncio
async def test_a_run_that_did_not_complete_says_why_with_the_document_it_was_given(monkeypatch):
    import json

    _patch(monkeypatch, flows=[_flow()])
    sent = _patch_delivery(monkeypatch, answer=204)

    delivery = await flow_platform.deliver_callback(  # type: ignore[arg-type]
        _FakeDb(run=_callback_run("failed", "node 'Decide' failed")), _RUN_ID
    )

    assert delivery.outcome == "delivered"
    body = json.loads(sent[0].content)
    assert body["status"] == "failed"
    assert body["error"] == "node 'Decide' failed"
    assert body["document"] == _BUNDLE


@pytest.mark.parametrize(
    ("answer", "registered", "outcome"),
    [
        (410, True, "refused"),
        (401, True, "refused"),
        (429, True, "retry"),
        (503, True, "retry"),
        (None, True, "retry"),
        (200, False, "retry"),
    ],
)
@pytest.mark.asyncio
async def test_a_delivery_is_retried_unless_the_platform_refuses_it(monkeypatch, answer, registered, outcome):
    import httpx

    _patch(monkeypatch, flows=[_flow()])
    _patch_delivery(monkeypatch, answer=httpx.ConnectError("down") if answer is None else answer, registered=registered)

    delivery = await flow_platform.deliver_callback(_FakeDb(run=_callback_run("completed")), _RUN_ID)  # type: ignore[arg-type]

    assert delivery.outcome == outcome


@pytest.mark.parametrize(
    ("outcome", "kind", "retryable"),
    [("delivered", "completed", True), ("refused", "failed", False), ("retry", "failed", True)],
)
@pytest.mark.asyncio
async def test_the_delivery_execution_maps_the_outcome(monkeypatch, outcome, kind, retryable):
    from app.services.orchestration_adapters.flow_platform_callback import FlowPlatformCallbackAdapter

    monkeypatch.setattr(
        flow_platform, "deliver_callback", AsyncMock(return_value=flow_platform.CallbackDelivery(outcome, "why"))
    )
    execution = SimpleNamespace(payload={"flow_run_id": str(_RUN_ID)}, attempt_count=3)

    result = await FlowPlatformCallbackAdapter().execute(SimpleNamespace(db=None), execution)  # type: ignore[arg-type]

    assert result.kind == kind
    if kind == "failed":
        assert result.retryable is retryable
    if outcome == "retry":
        assert result.backoff_seconds == 120.0


def test_the_backoff_doubles_up_to_half_an_hour():
    assert [flow_platform.callback_backoff_seconds(a) for a in (1, 2, 3, 8)] == [30.0, 60.0, 120.0, 1800.0]


def test_every_path_that_ends_a_flow_run_queues_its_callback():
    """A run ended where no callback is queued would leave the platform's step waiting forever."""
    import ast
    import pathlib

    terminal = {
        "FLOW_RUN_STATUS_COMPLETED",
        "FLOW_RUN_STATUS_FAILED",
        "FLOW_RUN_STATUS_CANCELLED",
        "FLOW_RUN_STATUS_SKIPPED",
    }
    app_dir = pathlib.Path(flow_platform.__file__).resolve().parents[1]
    missing: list[str] = []
    found = 0
    for path in app_dir.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            ends_a_run = any(
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Attribute) and t.attr == "status" for t in node.targets)
                and isinstance(node.value, ast.Name)
                and node.value.id in terminal
                for node in ast.walk(func)
            )
            if not ends_a_run:
                continue
            found += 1
            queues = any(
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", getattr(node.func, "id", None))
                in ("queue_platform_callback", "_queue_platform_callback")
                for node in ast.walk(func)
            )
            if not queues:
                missing.append(f"{path.relative_to(app_dir.parent)}:{func.lineno} {func.name}")
    assert found >= 7
    assert missing == []
