# SPDX-License-Identifier: Apache-2.0
"""#3112: a ticket recorded with record_ctem_case_ticket of the declared ticketing integration joins the sync.

A manual case, a split case or a ticket a person opened and an agent recorded has no
sync record; the first sync step (the tool, the scheduled pass, an inbound status)
adopts it, so a done ticket asks the re-test once and nothing opens a second ticket.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services.ctem.cases import ticket_record
from app.services.ctem.scoping import pending_events
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_ticketing import (  # noqa: F401  (_behaviors: the autouse fixture reading _row's Default)
    NOW,
    SYNC,
    FakeAdapter,
    FakeSession,
    _behaviors,
    _case,
    _row,
    _SyncSession,
)


def _db() -> Any:
    return FakeSession()


def _adapter() -> Any:
    return FakeAdapter()


def _managed(case: Any) -> dict[str, Any]:
    ticket = tk.managed_ticket(case)
    assert ticket is not None
    return ticket


def _recorded(case: Any, *, integration: str = "jira", key: str = "ITS-42", status: str = "open") -> None:
    ticket_record.record_ticket(_db(), case, integration=integration, key=key, status=status, now=NOW)


def _connected(monkeypatch: pytest.MonkeyPatch, org: uuid.UUID, adapter: Any, integration: str = "i") -> None:
    from app.services.organization import profile as oc

    row = _row(org, {"integration": integration, "project": "ITS"})

    async def _current(db: object, organization_id: object = None) -> object:
        return row

    async def _adapter_for(db: object, *, target: object = None, repository: str = "") -> Any:
        return adapter

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tk, "adapter_for", _adapter_for)


@pytest.mark.asyncio
async def test_a_recorded_ticket_reaching_done_is_adopted_and_asks_the_retest_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.uuid4()
    case = _case(organization_id=org, remediation_kind="manual")
    _recorded(case)
    assert tk.managed_ticket(case) is None
    adapter = _adapter()
    adapter.tickets["ITS-42"] = tk.RemoteTicket(key="ITS-42", url="u", status="done", external_status="Done")
    _connected(monkeypatch, org, adapter)
    events = pending_events.PendingEvents()

    answer = await tk.sync_one(_db(), case, events=events, now=NOW)

    assert answer["action"] == "pulled" and answer["retest_requested"] is True
    assert answer["ticket"]["key"] == "ITS-42" and answer["ticket"]["sync"]["state"] == "in_sync"
    # Stored under the declared integration id, one entry, nothing created.
    assert [(t["integration"], t["key"]) for t in case.tickets] == [("i", "ITS-42")]
    assert adapter.created == 0 and case.state == "validating"
    again = await tk.sync_one(_db(), case, events=events, now=NOW)
    assert again["retest_requested"] is False
    assert [name for name, _d, _i in events.items] == [tk.CASE_RETEST_REQUESTED]


@pytest.mark.asyncio
async def test_a_recorded_ticket_still_open_is_linked_without_a_retest(monkeypatch: pytest.MonkeyPatch) -> None:
    org = uuid.uuid4()
    case = _case(organization_id=org)
    _recorded(case, integration="i")
    adapter = _adapter()
    adapter.tickets["ITS-42"] = tk.RemoteTicket(key="ITS-42", url="u", status="open", external_status="To Do")
    _connected(monkeypatch, org, adapter)

    answer = await tk.sync_one(_db(), case, now=NOW)

    assert answer["action"] == "pulled" and answer["retest_requested"] is False
    assert answer["ticket"]["key"] == "ITS-42" and answer["ticket"]["sync"]["state"] == "in_sync"
    assert "no ticket asked for this case" not in answer["notes"]


@pytest.mark.asyncio
async def test_a_recorded_ticket_of_another_integration_stays_a_reference_and_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = uuid.uuid4()
    case = _case(organization_id=org)
    _recorded(case, integration="servicenow", key="INC0012")
    _connected(monkeypatch, org, _adapter())

    answer = await tk.sync_one(_db(), case, now=NOW)

    assert answer["ticket"] is None and answer["action"] == "none"
    assert any("servicenow:INC0012" in note for note in answer["notes"])
    assert "no ticket asked for this case" not in answer["notes"]
    assert "sync" not in case.tickets[0]


@pytest.mark.asyncio
async def test_create_on_a_case_holding_a_recorded_ticket_opens_nothing() -> None:
    case = _case()
    _recorded(case)
    adapter = _adapter()
    adapter.tickets["ITS-42"] = tk.RemoteTicket(key="ITS-42", url="u", status="open")

    outcome = await tk.ensure_ticket(_db(), case, adapter, SYNC, integration="i", now=NOW)

    assert outcome.notes == ["already linked"] and not outcome.created and adapter.created == 0
    assert _managed(case)["key"] == "ITS-42"
    created = await tk.sync_case(_db(), case, adapter, SYNC, integration="i", create=True, now=NOW)
    assert created.action == "pulled" and adapter.created == 0


@pytest.mark.asyncio
async def test_an_inbound_jira_status_moves_the_case_of_a_recorded_ticket(monkeypatch: pytest.MonkeyPatch) -> None:
    org = uuid.uuid4()
    case = _case(organization_id=org)
    other = _case(organization_id=org)
    _recorded(case, integration="jira")
    _connected(monkeypatch, org, _adapter(), integration="jira-1")
    db: Any = _SyncSession([other, case])
    events = pending_events.PendingEvents()

    done = await tk.apply_inbound_status(
        db, provider="jira", integration_id="jira-1", key="ITS-42", status_name="Done", category="done", events=events
    )

    assert done is not None and done.retest_requested and case.state == "validating"
    assert _managed(case)["integration"] == "jira-1" and other.tickets == []
    assert (
        await tk.apply_inbound_status(db, provider="jira", integration_id="jira-1", key="ITS-9", status_name="Done")
        is None
    )


@pytest.mark.asyncio
async def test_record_stores_the_declared_integration_id_for_its_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.organization import profile as oc

    org, declared = uuid.uuid4(), uuid.uuid4()
    case = _case(organization_id=org)
    row = _row(org, {"integration": str(declared)})

    async def _current(db: object, organization_id: object = None) -> object:
        return row

    class _Db:
        async def get(self, _model: object, ident: object) -> object:
            return type("I", (), {"provider": "jira"})() if ident == declared else None

    monkeypatch.setattr(oc, "current_version", _current)
    db: Any = _Db()
    assert await tk.declared_integration_key(db, case, "Jira") == str(declared)
    assert await tk.declared_integration_key(db, case, str(declared)) == str(declared)
    assert await tk.declared_integration_key(db, case, "servicenow") == "servicenow"
    assert await tk.declared_integration_key(db, _case(), "jira") == "jira"  # another organization
