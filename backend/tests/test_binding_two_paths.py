"""An agent's integrations reach a run by two paths only.

A direct binding is used as bound by every run that reached the agent, whoever
it acts for; a per-user binding (or an integration whose people each connect
their own account) acts with the person's own account, or not at all. Nothing
is swapped in at run time: a binding the run does not use is named, never
replaced (``integration_tools.resolve_agent_integration_bindings``).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services import integration_credentials, integration_tools
from app.services.integration_user_credentials import CREDENTIAL_MODE_PER_USER

_OWNER = uuid.uuid4()
_ASKER = uuid.uuid4()


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)

    def scalars(self):
        return self


class _Db:
    def __init__(self, *results):
        self._results = list(results)
        self.statements: list = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _Result(self._results.pop(0) if self._results else [])


def _row(**overrides):
    values = {
        "id": uuid.uuid4(),
        "provider": "microsoft",
        "name": "Owner mailbox",
        "user_id": _OWNER,
        "oauth_token_owner_id": _OWNER,
        "credential_mode": CREDENTIAL_MODE_PER_USER,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def connected(monkeypatch):
    found: set[str] = set()

    async def fake(_db, _ids, _user):
        return set(found)

    monkeypatch.setattr(integration_tools, "connected_user_ids", fake)
    return found


async def test_a_per_user_binding_without_the_person_s_account_is_dropped_and_named(connected):
    row = _row()
    bindings = {"microsoft": str(row.id)}
    origins = {"microsoft": integration_tools.DIRECT_BINDING_ORIGIN}
    withheld: list[dict] = []

    dropped = await integration_tools.drop_unconnected_per_user_bindings(
        _Db([row]), bindings, origins, acting_user_id=_ASKER, withheld=withheld
    )

    assert dropped == ["microsoft"]
    assert bindings == {} and origins == {}
    assert withheld and withheld[0]["binding_key"] == "microsoft"


async def test_a_per_user_binding_with_the_person_s_account_is_kept(connected):
    row = _row()
    connected.add(str(row.id))
    bindings = {"microsoft": str(row.id)}

    dropped = await integration_tools.drop_unconnected_per_user_bindings(
        _Db([row]), bindings, {}, acting_user_id=_ASKER
    )

    assert dropped == []
    assert bindings == {"microsoft": str(row.id)}


async def test_the_holder_of_a_per_user_integration_keeps_it(connected):
    row = _row()
    bindings = {"microsoft": str(row.id)}

    assert (
        await integration_tools.drop_unconnected_per_user_bindings(_Db([row]), bindings, {}, acting_user_id=_OWNER)
        == []
    )
    assert bindings == {"microsoft": str(row.id)}


async def test_no_person_drops_nothing_and_reads_nothing(connected):
    db = _Db()
    bindings = {"microsoft": str(uuid.uuid4())}

    assert await integration_tools.drop_unconnected_per_user_bindings(db, bindings, {}, acting_user_id=None) == []
    assert db.statements == []


async def test_a_consult_for_another_person_uses_the_owner_s_mailbox_as_bound_and_nothing_else(monkeypatch):
    """The incident shape: an agent bound only to its owner's personal
    mailbox, reached for another person who has a mailbox of their own. The run
    gets the bound integration, and never the other person's."""
    owner_mailbox = str(uuid.uuid4())
    agent = SimpleNamespace(
        id=uuid.uuid4(),
        name="Mail desk",
        user_id=_OWNER,
        is_company_managed=False,
        integration_bindings={"microsoft": [owner_mailbox]},
        integration_template_bindings=[],
        integration_withholding=None,
    )

    async def no_orphans(*_a, **_k):
        return []

    monkeypatch.setattr(integration_credentials, "drop_orphaned_bindings", no_orphans)
    # The bound row is shared-mode (not per_user): the per-user query finds nothing.
    db = _Db([])

    resolved = await integration_tools.resolve_agent_integration_bindings(db, agent, str(_ASKER))

    assert resolved.bindings == {"microsoft": owner_mailbox}
    assert resolved.origins == {"microsoft": integration_tools.DIRECT_BINDING_ORIGIN}
    assert resolved.withheld == []
    # One read (the per-user check); no template candidate query.
    assert len(db.statements) == 1


async def test_a_template_binding_with_nothing_of_the_person_s_resolves_to_nothing(monkeypatch):
    from sqlalchemy import true

    agent = SimpleNamespace(
        id=uuid.uuid4(),
        name="Per-user desk",
        user_id=_OWNER,
        is_company_managed=False,
        integration_bindings={},
        integration_template_bindings=["microsoft"],
        integration_withholding=None,
    )

    async def no_orphans(*_a, **_k):
        return []

    async def candidates(*_a, **_k):
        return true()

    monkeypatch.setattr(integration_credentials, "drop_orphaned_bindings", no_orphans)
    monkeypatch.setattr(integration_tools, "template_candidate_filter", candidates)

    resolved = await integration_tools.resolve_agent_integration_bindings(_Db([]), agent, str(_ASKER))

    assert resolved.bindings == {}
