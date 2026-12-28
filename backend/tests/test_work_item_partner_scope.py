"""A work item filed in an A2A partner's task carries that task's scope to the run it starts.

The item's payload records the scope (``a2a.partner_scope.carry_partner_scope``,
the keys an assignment run's trigger payload uses); every path that starts a
run from an item reopens it, so the run gets what the partner's task gets: no
runner. Without a database: the create, update and
round trip against PostgreSQL are in ``test_work_item_partner_scope_postgres.py``.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.a2a.partner_scope import (
    PARTNER_PRINCIPAL_PAYLOAD_KEY,
    PARTNER_TASK_PAYLOAD_KEY,
    PartnerPrincipal,
    carry_partner_scope,
    current_partner,
    in_partner_task,
    partner_task_scope,
    public_partner_scope,
    queued_partner_principal,
    queued_partner_task,
    reopened_partner_scope,
    withhold_runner_tools,
)
from app.tools.base import CompositeToolExecutor

PARTNER = PartnerPrincipal(exposure_id=uuid.UUID(int=7), client_id="partner-1")
OTHER = PartnerPrincipal(exposure_id=uuid.UUID(int=8), client_id="someone-else")


def _scoped(principal: PartnerPrincipal | None, **rest) -> dict:
    named = principal.as_payload() if principal is not None else None
    return {**rest, PARTNER_TASK_PAYLOAD_KEY: True, PARTNER_PRINCIPAL_PAYLOAD_KEY: named}


def _run_in(payload: dict | None) -> bool:
    """Whether a run started from *payload* withholds the runners."""
    with reopened_partner_scope(payload):
        return withhold_runner_tools(CompositeToolExecutor())


IN_SCOPE = True
OUT_OF_SCOPE = False


class TestThePayloadRecordsTheScope:
    def test_an_item_filed_in_a_partner_task_takes_its_scope(self):
        with partner_task_scope(principal=PARTNER):
            payload = carry_partner_scope({"k": 1})
            assert queued_partner_principal(carry_partner_scope(None)) == PARTNER
        assert payload is not None and payload["k"] == 1
        assert queued_partner_principal(payload) == PARTNER

    def test_any_other_item_is_unchanged(self):
        assert carry_partner_scope({"k": 1}) == {"k": 1}
        assert carry_partner_scope(None) is None

    def test_a_writer_cannot_name_a_scope(self):
        assert carry_partner_scope(_scoped(OTHER, k=1)) == {"k": 1}
        assert carry_partner_scope(_scoped(OTHER, k=1), {"k": 0}) == {"k": 1}

    def test_a_scoped_item_stays_scoped_whoever_writes(self):
        stored = _scoped(PARTNER, k=1)
        kept = carry_partner_scope({"k": 2}, stored)
        assert kept is not None and kept["k"] == 2 and queued_partner_principal(kept) == PARTNER
        assert queued_partner_principal(carry_partner_scope(_scoped(OTHER, k=2), stored)) == PARTNER
        with partner_task_scope(principal=PartnerPrincipal(PARTNER.exposure_id, PARTNER.client_id, uuid.uuid4())):
            assert queued_partner_principal(carry_partner_scope({"k": 2}, stored)) == PARTNER

    def test_another_partner_writing_it_keeps_the_scope_and_names_no_partner(self):
        with partner_task_scope(principal=OTHER):
            mixed = carry_partner_scope({"k": 2}, _scoped(PARTNER, k=1))
        assert queued_partner_task(mixed) and queued_partner_principal(mixed) is None
        assert _run_in(mixed) == IN_SCOPE

    def test_a_partner_task_writing_an_unscoped_payload_scopes_it(self):
        with partner_task_scope(principal=PARTNER):
            assert queued_partner_principal(carry_partner_scope({"k": 2}, {"k": 1})) == PARTNER

    def test_a_read_shows_the_scope_as_a_flag_never_the_partner(self):
        from app.models.work_item import WorkItem
        from app.services.work_item import serialize_work_item

        assert public_partner_scope(_scoped(PARTNER, k=1)) == {"k": 1, PARTNER_TASK_PAYLOAD_KEY: True}
        assert public_partner_scope({"k": 1}) == {"k": 1}
        item = WorkItem(
            id=uuid.uuid4(),
            title="Check",
            status="open",
            priority="medium",
            source="agent",
            payload=_scoped(PARTNER, k=1),
        )
        assert serialize_work_item(item)["payload"] == {"k": 1, PARTNER_TASK_PAYLOAD_KEY: True}
        assert queued_partner_principal(item.payload) == PARTNER


@pytest.mark.asyncio
@pytest.mark.parametrize("in_scope", [True, False], ids=["partner", "other"])
async def test_create_work_item_files_the_scoped_payload(monkeypatch, in_scope):
    """What the create stores is the payload every later step of it reads."""
    from app.services import work_item as wi_service
    from app.services.company_managed_writes import person_writer

    seen: list = []

    class _StopError(Exception):
        pass

    def _capture(payload):
        seen.append(payload)
        raise _StopError

    monkeypatch.setattr("app.services.scheduled_work_items.refuse_generic_action_write", _capture)
    with partner_task_scope(in_scope, principal=PARTNER), pytest.raises(_StopError):
        await wi_service.create_work_item(
            user_id=str(uuid.uuid4()),
            title="Check",
            owner_agent_id=str(uuid.uuid4()),
            payload=_scoped(OTHER, k=1),
            writer=person_writer(is_admin=False),
        )
    assert seen[0]["k"] == 1
    assert queued_partner_principal(seen[0]) == (PARTNER if in_scope else None)
    assert queued_partner_task(seen[0]) is in_scope


@pytest.mark.asyncio
async def test_a_partner_task_does_not_answer_a_decision():
    from app.services import work_item as wi_service
    from app.services.company_managed_writes import person_writer

    with partner_task_scope(principal=PARTNER), pytest.raises(ValueError, match="partner"):
        await wi_service.answer_work_item(
            str(uuid.uuid4()), user_id=str(uuid.uuid4()), option="yes", writer=person_writer(is_admin=False)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("in_scope", [True, False], ids=["partner", "other"])
async def test_the_inbox_dispatch_starts_the_run_in_the_claimed_rows_scope(monkeypatch, in_scope):
    from app.services import assignment_engine, autonomous
    from app.services import work_item as wi_service

    item_id = str(uuid.uuid4())
    read: list[str] = []
    recorded: list[dict] = []

    async def _stored(work_item_id):
        read.append(work_item_id)
        return _scoped(PARTNER) if in_scope else None

    async def _trigger(*, payload, **_kwargs):
        assert (in_partner_task(), current_partner()) == ((True, PARTNER) if in_scope else (False, None))
        recorded.append(assignment_engine._with_partner_scope(payload))
        return str(uuid.uuid4())

    async def _not_revoked(work_item_id):
        return False

    monkeypatch.setattr(wi_service, "stored_partner_scope", _stored)
    monkeypatch.setattr(wi_service, "withdraw_revoked_partner_item", _not_revoked)
    monkeypatch.setattr(autonomous, "trigger_assignment", _trigger)
    # The serialized item shows the flag alone: the scope is read from the row.
    item = {"id": item_id, "title": "Check", "payload": {PARTNER_TASK_PAYLOAD_KEY: True} if in_scope else {}}
    run_id = await autonomous._dispatch_inbox_item(
        object(),
        SimpleNamespace(name="Inbox"),
        SimpleNamespace(name="Desk"),
        item,
        owner_user_id=str(uuid.uuid4()),
        writer=None,
        cap=1,
    )
    assert run_id is not None and not in_partner_task() and read == [item_id]
    (trigger_payload,) = recorded
    assert queued_partner_principal(trigger_payload) == (PARTNER if in_scope else None)
    # The assignment worker reopens it from the run's trigger payload.
    assert _run_in(trigger_payload) == (IN_SCOPE if in_scope else OUT_OF_SCOPE)


class _Session:
    def __init__(self, row):
        self.row = row

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, _statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self.row)

    async def commit(self):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("in_scope", [True, False], ids=["partner", "other"])
async def test_the_ci_completion_dispatch_starts_the_run_in_the_items_scope(monkeypatch, in_scope):
    from datetime import UTC, datetime

    from app.core import database
    from app.services import assignment_engine, shared_state_pull_requests
    from app.services import work_item as wi_service
    from app.services import work_item_pull_requests as wipr

    row = SimpleNamespace(
        id=uuid.uuid4(), status="open", payload=_scoped(PARTNER, k=1) if in_scope else {"k": 1}, user_id=None
    )
    seen: list = []

    async def _none(*_a, **_k):
        return None

    async def _false(*_a, **_k):
        return False

    async def _inbox(_db, _item):
        return SimpleNamespace(
            source=(SimpleNamespace(id=uuid.uuid4()), SimpleNamespace(id=uuid.uuid4())),
            user_id=None,
            writer=None,
            name="Inbox",
        )

    async def _trigger(**_kwargs):
        seen.append((in_partner_task(), current_partner()))
        return str(uuid.uuid4())

    monkeypatch.setattr(database, "async_session", lambda: _Session(row))
    monkeypatch.setattr(wi_service, "waits_on_items", lambda _item: False)
    monkeypatch.setattr(wi_service, "clear_red_deferral", lambda _item: False)
    monkeypatch.setattr(wi_service, "publish_transition", _none)
    monkeypatch.setattr(wi_service, "get_work_item", _none)
    monkeypatch.setattr(wi_service, "record_claim_run", _none)
    monkeypatch.setattr(wipr, "moved_head", lambda *_a: None)
    monkeypatch.setattr(wipr, "_owner_inbox", _inbox)
    monkeypatch.setattr(wipr, "_live_red_carrier", _none)
    monkeypatch.setattr(shared_state_pull_requests, "live_pull_request_lease", _none)
    monkeypatch.setattr(assignment_engine, "has_active_run", _false)
    monkeypatch.setattr(assignment_engine, "trigger_assignment", _trigger)

    done = wipr.CiCompleted(
        repo="acme/widget",
        number=7,
        head_sha="a" * 40,
        conclusion="success",
        run_url=None,
        run_name="CI",
        dispatch_key="k",
    )
    answer = await wipr._dispatch(row.id, done, datetime.now(UTC))
    assert answer.startswith("dispatched to 'Inbox'")
    assert seen == [(True, PARTNER) if in_scope else (False, None)]
    assert not in_partner_task()


@pytest.mark.asyncio
async def test_a_flow_inbox_runs_a_partners_item_in_its_scope(monkeypatch):
    """A flow keeps taking a partner's items; the run's worker reopens the scope,
    and an item whose exposure was revoked is passed over for the next one."""
    from app.models.flow_run import FLOW_RUN_STATUS_PENDING
    from app.services import flow_runner, flow_triggers
    from app.services import work_item as wi_service
    from app.services.orchestration_adapters.base import AdapterContext
    from app.services.orchestration_adapters.flow import FlowAdapter

    revoked, scoped, plain = (str(uuid.uuid4()) for _ in range(3))
    queue = [revoked, scoped, plain]
    executions: list[dict] = []
    flow = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        version_number=1,
        graph={},
        is_company_managed=False,
        shared_group_ids=None,
        shared_user_ids=None,
        access_restricted=False,
    )
    inbox = SimpleNamespace(
        owner_agent_id=str(uuid.uuid4()), writer=None, user_id=None, correlation_prefix=None, priority_min=None
    )

    async def _flows(_db, _kind):
        return [(flow, [{"id": "t1"}])]

    async def _nothing(*_a, **_k):
        return None

    async def _candidates(**_kwargs):
        return [{"id": item_id} for item_id in queue]

    async def _claim(item_id, **_kwargs):
        queue.remove(item_id)
        return {"claimed": True, "work_item": {"id": item_id, "payload": {}}}

    async def _revoked(item_id):
        return item_id == revoked

    async def _stored(item_id):
        return _scoped(PARTNER) if item_id == scoped else None

    async def _create_execution(_db, *, payload, **_kwargs):
        executions.append(payload)

    class _DB:
        def add(self, run):
            run.id = uuid.uuid4()

        flush = commit = rollback = _nothing

    monkeypatch.setattr(flow_triggers, "_active_flows_with_trigger", _flows)
    monkeypatch.setattr(flow_triggers, "_skip_ownerless", lambda *_a: False)
    monkeypatch.setattr(flow_triggers, "flow_work_item_inbox", lambda *_a: inbox)
    monkeypatch.setattr(flow_triggers, "hold_back_if_ai_required", _nothing)
    monkeypatch.setattr(wi_service, "list_dispatchable_work_items", _candidates)
    monkeypatch.setattr(wi_service, "claim_work_item", _claim)
    monkeypatch.setattr(wi_service, "withdraw_revoked_partner_item", _revoked)
    monkeypatch.setattr(wi_service, "stored_partner_scope", _stored)
    monkeypatch.setattr("app.services.assignment_pause.refuse_flow_if_owner_deactivated", _nothing)
    monkeypatch.setattr("app.services.orchestration_engine.create_execution", _create_execution)
    monkeypatch.setattr("app.services.orchestration_engine.notify_orchestration_wake", _nothing)

    assert await flow_triggers.process_work_item_flows(_DB()) == 1
    assert await flow_triggers.process_work_item_flows(_DB()) == 1
    assert not queue and not in_partner_task()

    seen: list = []

    class _Walker:
        def __init__(self, *_a, **_k):
            return None

        async def run_burst(self):
            seen.append((in_partner_task(), current_partner()))
            return SimpleNamespace(kind="completed", error=None)

    class _WorkerDB:
        def __init__(self, run):
            self.rows = [run, SimpleNamespace(id=run.user_id)]

        async def execute(self, _statement):
            row = self.rows.pop(0)
            return SimpleNamespace(scalar_one_or_none=lambda: row)

        async def flush(self):
            return None

    monkeypatch.setattr(flow_runner, "FlowWalker", _Walker)
    for payload in executions:
        run = SimpleNamespace(
            id=uuid.UUID(payload["run_id"]),
            status=FLOW_RUN_STATUS_PENDING,
            user_id=uuid.uuid4(),
            trigger_context={},
            error=None,
        )
        ctx = AdapterContext(db=_WorkerDB(run), worker_id="w1")
        await FlowAdapter().execute(ctx, SimpleNamespace(payload=payload))
    assert seen == [(True, PARTNER), (False, None)] and not in_partner_task()


def _flushed(monkeypatch, item, *, created: bool) -> dict | None:
    """The payload *item* is flushed with in a partner's task."""
    from app.a2a import partner_scope

    session = SimpleNamespace(new={item} if created else set(), dirty=set() if created else {item})
    history = SimpleNamespace(deleted=[], has_changes=lambda: True)
    attrs = SimpleNamespace(**{name: SimpleNamespace(history=history) for name in partner_scope._ITEM_CONTENT})

    class _Attrs:
        def __getitem__(self, name):
            return getattr(attrs, name)

    monkeypatch.setattr(partner_scope, "sa_inspect", lambda _item: SimpleNamespace(attrs=_Attrs()))
    with partner_task_scope(principal=PARTNER):
        partner_scope._scope_written_items(session, None, None)
    return item.payload


@pytest.mark.parametrize(
    ("created", "action_mode", "named"),
    [(True, None, PARTNER), (True, "exact", PARTNER), (False, None, None), (False, "exact", None)],
    ids=["filed", "scheduled", "edited", "edits-a-scheduled-one"],
)
def test_whatever_a_partner_task_writes_takes_its_scope(monkeypatch, created, action_mode, named):
    from app.models.work_item import WorkItem

    item = WorkItem(title="Own", payload={"k": 1}, action_mode=action_mode)
    payload = _flushed(monkeypatch, item, created=created)
    assert queued_partner_task(payload) and queued_partner_principal(payload) == named
