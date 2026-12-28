"""Integrations a shared agent lends, and the ones its owner withholds
(``Agent.integration_withholding``).

Sharing an agent lends its owner's personal integrations it binds: a member
chatting with it, or running it, acts on the owner's account, but nothing is
granted outside the agent - the integration is not the member's, they cannot
list it or bind it elsewhere. The owner withholds one explicitly. These tests
pin the seams: what an agent lends (``lent_integration_ids``), the write rule
(``checked_integration_withholding``) and the runs' drop
(``drop_withheld_bindings``): a withheld binding is dropped, never replaced.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import NamedTuple

import pytest
from fastapi import HTTPException

import app.services.integration_credentials as integration_credentials
from app.services.integration_credentials import (
    INTEGRATION_NOT_VISIBLE_REASON,
    checked_integration_withholding,
    drop_withheld_bindings,
    lent_integration_ids,
    shared_agent_personal_integrations,
    withheld_integration_ids,
)


class _Row(NamedTuple):
    id: uuid.UUID
    auth_type: str
    user_id: uuid.UUID | None
    oauth_share_acknowledged: bool


class _Scalars:
    def __init__(self, values):
        self._values = values

    def all(self):
        return self._values


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def scalars(self):
        return _Scalars(self._rows)


class _SequencedDB:
    """Answers each ``execute`` with the next configured row list."""

    def __init__(self, *answers):
        self._answers = list(answers)
        self.calls = 0

    async def execute(self, *_args, **_kwargs):
        self.calls += 1
        return _Result(self._answers.pop(0) if self._answers else [])


def _agent(owner, bindings, withheld):
    return SimpleNamespace(
        user_id=owner,
        integration_bindings=bindings,
        integration_withholding={"integration_ids": withheld} if withheld is not None else None,
    )


class _IntegRow(NamedTuple):
    id: uuid.UUID
    name: str
    provider: str
    shared_group_ids: list[str] | None
    shared_user_ids: list[str] | None = None


@pytest.mark.asyncio
async def test_editor_reads_the_shared_agent_personal_integrations_from_the_agent():
    """An editor cannot read the owner's rows: the agent answers the banner's
    list itself, without the rows already shared with one of its groups."""
    group = str(uuid.uuid4())
    mine, shared = uuid.uuid4(), uuid.uuid4()
    agent = SimpleNamespace(
        user_id=uuid.uuid4(),
        shared_group_ids=[group],
        integration_bindings={"hubspot": [str(mine)], "drata": [str(shared)]},
    )
    db = _SequencedDB(
        [
            _IntegRow(shared, "Drata", "drata", [group]),
            _IntegRow(mine, "HubSpot", "hubspot", None),
        ]
    )
    assert await shared_agent_personal_integrations(db, agent) == [
        {"id": str(mine), "name": "HubSpot", "provider": "hubspot"}
    ]


@pytest.mark.asyncio
async def test_an_agent_shared_with_people_only_lists_what_they_do_not_have():
    """No group: the people the agent is shared with still use the owner's
    rows through it, except a row already shared with one of them."""
    person = str(uuid.uuid4())
    mine, shared = uuid.uuid4(), uuid.uuid4()
    agent = SimpleNamespace(
        user_id=uuid.uuid4(),
        shared_group_ids=None,
        shared_user_ids=[person],
        integration_bindings={"hubspot": [str(mine)], "drata": [str(shared)]},
    )
    db = _SequencedDB(
        [
            _IntegRow(shared, "Drata", "drata", None, [person]),
            _IntegRow(mine, "HubSpot", "hubspot", None),
        ]
    )
    assert await shared_agent_personal_integrations(db, agent) == [
        {"id": str(mine), "name": "HubSpot", "provider": "hubspot"}
    ]


@pytest.mark.asyncio
async def test_a_row_held_by_only_some_of_the_agents_audience_is_still_listed():
    """A row is left out only when every group and person the agent is shared
    with holds it: the others still use the owner's credential."""
    group, alice, bob = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    alice_only, group_only, everyone = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    agent = SimpleNamespace(
        user_id=uuid.uuid4(),
        shared_group_ids=[group],
        shared_user_ids=[alice, bob],
        integration_bindings={"p": [str(alice_only), str(group_only), str(everyone)]},
    )
    db = _SequencedDB(
        [
            _IntegRow(alice_only, "Alice only", "p", None, [alice]),
            _IntegRow(group_only, "Group only", "p", [group]),
            _IntegRow(everyone, "Everyone", "p", [group], [alice, bob]),
        ]
    )
    assert [i["id"] for i in await shared_agent_personal_integrations(db, agent)] == [
        str(alice_only),
        str(group_only),
    ]


@pytest.mark.asyncio
async def test_an_agent_shared_with_nobody_lists_nothing():
    agent = SimpleNamespace(
        user_id=uuid.uuid4(),
        shared_group_ids=[],
        shared_user_ids=None,
        integration_bindings={"github": [str(uuid.uuid4())]},
    )
    db = _SequencedDB()
    assert await shared_agent_personal_integrations(db, agent) == []
    assert db.calls == 0


def test_an_agent_lends_every_bound_integration_by_default():
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    agent = _agent(uuid.uuid4(), {"github": [a], "jira": [b]}, None)
    assert lent_integration_ids(agent) == {a, b}
    assert withheld_integration_ids(agent) == set()


def test_a_withheld_integration_is_not_lent():
    a, b, unbound = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    agent = _agent(uuid.uuid4(), {"github": [a], "jira": [b]}, [b, unbound])
    assert lent_integration_ids(agent) == {a}
    # An unbound id withholds nothing.
    assert withheld_integration_ids(agent) == {b}


_NOW = "2026-11-05T12:00:00+00:00"


@pytest.mark.asyncio
async def test_an_editor_withholds_a_bound_integration():
    """Withholding only takes a credential away: whoever may edit the agent may."""
    editor = uuid.uuid4()
    held = str(uuid.uuid4())
    value = await checked_integration_withholding(
        actor_id=editor,
        agent_owner_id=uuid.uuid4(),
        current=None,
        integration_ids=[held],
        bindings={},
        now_iso=_NOW,
    )
    assert value == {"integration_ids": [held], "set_by": str(editor), "set_at": _NOW}


@pytest.mark.asyncio
async def test_withholding_nothing_clears_it_for_the_owner():
    owner = uuid.uuid4()
    held = str(uuid.uuid4())
    value = await checked_integration_withholding(
        actor_id=owner,
        agent_owner_id=owner,
        current={"integration_ids": [held]},
        integration_ids=[],
        bindings={},
        now_iso=_NOW,
    )
    assert value is None


@pytest.mark.asyncio
async def test_an_integration_not_bound_yet_can_be_withheld():
    """The share confirmation withholds an integration the same change binds."""
    held = str(uuid.uuid4())
    value = await checked_integration_withholding(
        actor_id=uuid.uuid4(),
        agent_owner_id=uuid.uuid4(),
        current=None,
        integration_ids=[held],
        bindings={},
        now_iso=_NOW,
    )
    assert value is not None and value["integration_ids"] == [held]


@pytest.mark.asyncio
async def test_only_the_owner_lends_a_withheld_integration_again():
    """Lending again lends the owner's account: an editor's write that drops a
    withheld id is refused, one that keeps it and adds another is not."""
    held, other = str(uuid.uuid4()), str(uuid.uuid4())
    bound = {"github": [held], "jira": [other]}
    with pytest.raises(HTTPException) as exc:
        await checked_integration_withholding(
            actor_id=uuid.uuid4(),
            agent_owner_id=uuid.uuid4(),
            current={"integration_ids": [held]},
            integration_ids=[],
            bindings=bound,
            now_iso=_NOW,
        )
    assert exc.value.status_code == 403
    value = await checked_integration_withholding(
        actor_id=uuid.uuid4(),
        agent_owner_id=uuid.uuid4(),
        current={"integration_ids": [held]},
        integration_ids=[held, other],
        bindings=bound,
        now_iso=_NOW,
    )
    assert value is not None and value["integration_ids"] == sorted([held, other])


@pytest.mark.asyncio
async def test_an_unbound_withheld_id_stays_withheld_whatever_an_editor_sends():
    """Unbinding keeps an id withheld, so rebinding it never lends it. An
    editor's write leaving it out is no re-lend (it lends nothing now) and
    keeps it; only the owner drops it."""
    owner, editor = uuid.uuid4(), uuid.uuid4()
    held, gone = str(uuid.uuid4()), str(uuid.uuid4())
    bound = {"github": [held]}
    value = await checked_integration_withholding(
        actor_id=editor,
        agent_owner_id=owner,
        current={"integration_ids": [held, gone]},
        integration_ids=[held],
        bindings=bound,
        now_iso=_NOW,
    )
    assert value is not None and value["integration_ids"] == sorted([held, gone])
    # Rebound, it is withheld again at once.
    agent = _agent(owner, {"github": [held], "jira": [gone]}, value["integration_ids"])
    assert withheld_integration_ids(agent) == {held, gone}
    # The owner may drop it.
    mine = await checked_integration_withholding(
        actor_id=owner,
        agent_owner_id=owner,
        current={"integration_ids": [held, gone]},
        integration_ids=[held],
        bindings=bound,
        now_iso=_NOW,
    )
    assert mine is not None and mine["integration_ids"] == [held]


@pytest.fixture
def visible(monkeypatch):
    """What ``visible_integration_ids`` answers: the ids put in the set."""
    seen: set[str] = set()

    async def _visible(_db, _user_id, ids, **_kwargs):
        return {str(i) for i in ids} & seen

    monkeypatch.setattr(integration_credentials, "visible_integration_ids", _visible)
    return seen


@pytest.mark.asyncio
async def test_a_run_drops_a_withheld_integration_for_someone_else(visible):
    owner = uuid.uuid4()
    lent, held = str(uuid.uuid4()), str(uuid.uuid4())
    agent = _agent(owner, {"github": [lent], "jira": [held]}, [held])
    effective = {"github": lent, "jira": held}
    origins = dict.fromkeys(effective, "agent_binding_inherited")
    withheld: list[dict] = []

    dropped = await drop_withheld_bindings(
        None, agent, effective, origins, acting_user_id=uuid.uuid4(), withheld=withheld
    )

    assert dropped == ["jira"]
    assert effective == {"github": lent}
    assert withheld == [
        {"binding_key": "jira", "provider": "jira", "integration_id": held, "reason": INTEGRATION_NOT_VISIBLE_REASON}
    ]


class _RowsDB:
    """Answers the row read of ``drop_withheld_bindings`` with the rows given."""

    def __init__(self, *rows):
        self._rows = list(rows)

    async def execute(self, *_args, **_kwargs):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self._rows))


def _row(integration_id: str, owner, **fields) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.UUID(integration_id),
        provider="jira",
        name="Owner Jira",
        user_id=owner,
        auth_type=fields.get("auth_type", "api_key"),
        oauth_share_acknowledged=fields.get("acknowledged", False),
        credential_mode=fields.get("credential_mode"),
    )


@pytest.mark.asyncio
async def test_a_run_keeps_a_withheld_integration_its_person_can_see(visible):
    owner = uuid.uuid4()
    held = str(uuid.uuid4())
    visible.add(held)
    agent = _agent(owner, {"jira": [held]}, [held])
    effective = {"jira": held}

    db = _RowsDB(_row(held, owner))
    assert await drop_withheld_bindings(db, agent, effective, acting_user_id=uuid.uuid4()) == []
    assert effective == {"jira": held}


@pytest.mark.asyncio
async def test_a_run_drops_a_withheld_integration_whose_unshared_token_its_person_sees(visible):
    """Seen but not usable (the owner's OAuth account, never shared): dropped and
    named, never replaced by anything of the person's."""
    owner = uuid.uuid4()
    held = str(uuid.uuid4())
    visible.add(held)
    agent = _agent(owner, {"jira": [held]}, [held])
    effective = {"jira": held}
    withheld: list[dict] = []

    db = _RowsDB(_row(held, owner, auth_type="oauth"))
    dropped = await drop_withheld_bindings(db, agent, effective, acting_user_id=uuid.uuid4(), withheld=withheld)

    assert dropped == ["jira"]
    assert effective == {}
    assert withheld == [
        {
            "binding_key": "jira",
            "provider": "jira",
            "integration_id": held,
            "reason": "oauth_credentials_not_shared",
            "integration_name": "Owner Jira",
        }
    ]


@pytest.mark.parametrize("acting", ["owner", "nobody"], ids=["owner", "no_person"])
@pytest.mark.asyncio
async def test_the_owners_own_run_keeps_what_it_withholds(visible, acting):
    owner = uuid.uuid4()
    held = str(uuid.uuid4())
    agent = _agent(owner, {"jira": [held]}, [held])
    effective = {"jira": held}

    dropped = await drop_withheld_bindings(None, agent, effective, acting_user_id=owner if acting == "owner" else None)

    assert dropped == []
    assert effective == {"jira": held}


@pytest.mark.asyncio
async def test_origins_limit_the_judgement_to_the_bindings_of_those_origins(visible):
    owner = uuid.uuid4()
    held = str(uuid.uuid4())
    agent = _agent(owner, {"jira": [held]}, [held])
    effective = {"jira": held}
    origins = {"jira": "assignment_binding_override"}

    dropped = await drop_withheld_bindings(
        None, agent, effective, origins, acting_user_id=uuid.uuid4(), origins=("agent_binding_inherited",)
    )

    assert dropped == []
