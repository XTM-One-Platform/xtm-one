"""A partner task's scope stays off the event bus (#2841).

An event a partner task raises (a work item it cancels, a signal it records)
is heard by listeners that start internal work: a ``platform_event``
assignment run, a flow, a task watch. That work reacts to the event; it is
not a hop of the task, so it runs outside the partner-task scope and records
none: its audit and its builder surface (``list_runs`` with ``assignment_id``)
are its own. The task's own hops (consult, transfer, delegation,
``delegate_to_assignment``) keep the scope (``test_a2a_identity_boundary.py``).
"""

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from app.a2a.partner_scope import (PARTNER_PRINCIPAL_PAYLOAD_KEY,
                                   PARTNER_TASK_PAYLOAD_KEY, PartnerPrincipal,
                                   current_partner, in_partner_task,
                                   partner_principal_payload,
                                   partner_task_scope,
                                   queued_partner_principal,
                                   queued_partner_task)
from app.services.event_bus import EventBus

pytestmark = pytest.mark.asyncio

_PARTNER = PartnerPrincipal(exposure_id=uuid.uuid4(), client_id="partner-1", task_id=uuid.uuid4())


class _CaptureDB:
    def __init__(self):
        self.added: list = []

    def add(self, obj):
        self.added.append(obj)

    async def execute(self, _stmt, _params=None):
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    async def flush(self):
        return None

    async def commit(self):
        return None


@pytest.fixture
def trigger(monkeypatch):
    """``trigger_assignment`` with its I/O stubbed: answers the trigger payload the run records."""
    from app.services import assignment_engine

    async def _ai_on(_assignment) -> bool:
        return False

    async def _create_execution(_db, **_kwargs):
        return SimpleNamespace(id=uuid.uuid4())

    async def _wake():
        return None

    monkeypatch.setattr(assignment_engine, "_refuse_if_ai_disabled", _ai_on)
    monkeypatch.setattr(assignment_engine, "create_execution", _create_execution)
    monkeypatch.setattr(assignment_engine, "notify_orchestration_wake", _wake)

    async def _trigger(payload: dict) -> dict:
        assignment = SimpleNamespace(
            id=uuid.uuid4(),
            agent_id=uuid.uuid4(),
            name="Supervise",
            enabled=True,
            delay=None,
            timeout_seconds=300,
            max_iterations=None,
            user_id=uuid.uuid4(),
            run_as_user_id=None,
            is_company_managed=True,
        )
        agent = SimpleNamespace(enabled=True, name="Supervisor", max_iterations=None)
        db = _CaptureDB()
        await assignment_engine.trigger_assignment(assignment, agent, payload=dict(payload), db=db)
        (run,) = db.added
        return run.trigger_payload

    return _trigger


def _delegation_payload() -> dict:
    """The partner keys a background delegation records (``sub_agent.py``), read in the current context."""
    return {
        "task": "look into it",
        PARTNER_TASK_PAYLOAD_KEY: in_partner_task(),
        PARTNER_PRINCIPAL_PAYLOAD_KEY: partner_principal_payload(),
    }


async def _drain(bus: EventBus) -> None:
    """Await every background listener task, the ones a listener emits included.

    Awaiting a task that is already done does not yield to the loop, so the
    ``discard`` done-callback it scheduled never runs and a loop on the set alone
    spins on that finished task forever. Wait on the pending tasks only, until
    none is left.
    """
    while pending := [task for task in bus._background_tasks if not task.done()]:
        await asyncio.gather(*pending)


@pytest.mark.parametrize("wait", [False, True], ids=["background", "awaited"])
class TestAListenerRunsOutsideThePartnerScope:
    async def test_the_listener_sees_no_partner(self, wait):
        bus = EventBus()
        seen: list = []

        async def _listener(_event):
            seen.append((in_partner_task(), current_partner()))

        bus.add_listener("work_item.completed", _listener)
        with partner_task_scope(principal=_PARTNER):
            await bus.emit("work_item.completed", {"work_item_id": "x"}, wait=wait)
            # The emitter keeps its own scope.
            assert in_partner_task() and current_partner() == _PARTNER
        await _drain(bus)
        # No partner in the listener: list_runs reads the run history unscoped (agent_builder).
        assert seen == [(False, None)]

    async def test_the_run_a_listener_starts_records_no_scope(self, wait, trigger):
        """Acceptance steps 1 and 2: the subscriber's run has no partner keys."""
        bus = EventBus()
        payloads: list = []

        async def _listener(event):
            payloads.append(await trigger({"trigger_type": "platform_event", **event.data}))

        bus.add_listener("work_item.completed", _listener)
        with partner_task_scope(principal=_PARTNER):
            await bus.emit("work_item.completed", {"event": "work_item.completed"}, wait=wait)
        await _drain(bus)
        (payload,) = payloads
        assert PARTNER_TASK_PAYLOAD_KEY not in payload
        assert PARTNER_PRINCIPAL_PAYLOAD_KEY not in payload
        assert not queued_partner_task(payload)
        assert queued_partner_principal(payload) is None

    async def test_sibling_delegations_and_their_listeners_carry_no_scope(self, wait, trigger):
        """Acceptance step 3, with two sibling delegations of the same parent run: neither
        child records the partner, and the listener runs their ``run.completed`` starts record none."""
        bus = EventBus()
        children: list = []
        listener_runs: list = []

        async def _loop_run(_event):
            # The run a listener started delegates twice in the background, then each child
            # completes and raises run.completed.
            for _ in range(2):
                children.append(_delegation_payload())
                await bus.emit("run.completed", {"event": "run.completed"}, wait=wait)

        async def _supervisor(event):
            listener_runs.append(await trigger({"trigger_type": "platform_event", **event.data}))

        bus.add_listener("work_item.completed", _loop_run)
        bus.add_listener("run.completed", _supervisor)
        with partner_task_scope(principal=_PARTNER):
            await bus.emit("work_item.completed", {"event": "work_item.completed"}, wait=wait)
        await _drain(bus)

        assert len(children) == 2
        for child in children:
            assert not queued_partner_task(child)
            assert queued_partner_principal(child) is None
        assert len(listener_runs) == 2
        for payload in listener_runs:
            assert PARTNER_TASK_PAYLOAD_KEY not in payload
            assert PARTNER_PRINCIPAL_PAYLOAD_KEY not in payload


async def test_the_partner_tasks_own_hops_keep_the_scope(trigger):
    """Acceptance step 4: what the task starts itself, off the bus, still records it."""
    with partner_task_scope(principal=_PARTNER):
        payload = await trigger({"trigger_type": "delegation", "task": "do it"})
        delegation = _delegation_payload()
    assert queued_partner_principal(payload) == _PARTNER
    assert queued_partner_principal(delegation) == _PARTNER


async def test_the_platform_bus_is_covered():
    """The process-wide bus the platform publishes on resets the scope too."""
    from app.services.event_bus import event_bus

    seen: list = []

    async def _listener(_event):
        seen.append(in_partner_task())

    event_bus.add_listener("test.partner_scope_2841", _listener)
    try:
        with partner_task_scope(principal=_PARTNER):
            await event_bus.emit("test.partner_scope_2841", {}, wait=True)
    finally:
        event_bus.remove_listener("test.partner_scope_2841", _listener)
    assert seen == [False]
