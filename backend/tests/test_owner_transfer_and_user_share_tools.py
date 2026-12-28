"""Owner transfer and per-user sharing of integrations, knowledge bases and agents from the tools (#6097).

What these pin:

* ``update_integration`` and ``update_knowledge_base`` declare ``owner``,
  ``keep_former_owner_access``, ``users``, ``users_permission`` and
  ``binding_mode`` (the knowledge base its groups too); ``update_agent``
  declares ``owner`` and ``keep_former_owner_access``;
* an integration or knowledge base owner change is an administrator's: a
  non-admin is refused before any address is looked up, nothing committed;
* an administrator's transfer goes through ``apply_owner_transfer`` with the
  entity type the REST route writes (``integration``, ``knowledge_base``); on an
  integration the stored OAuth token is recorded as the former owner's;
* ``keep_former_owner_access`` leaves the former owner a manage grant;
* an integration is shared with one person and the share is removed again;
* ``update_agent(owner=...)`` goes through ``transfer_agent_owner``, the
  ``POST /agents/{id}/transfer`` writer, and a caller who is neither the owner
  nor an admin is refused before the lookup.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import app.api.v1.agents as agents_api
import app.api.v1.helpers as api_helpers
import app.core.database as database
import app.services.integration_credentials as integration_credentials
import app.services.share_principals as share_principals
from app.services.builtin_tools import build_agent_builder_tool
from app.services.share_principals import Principal, ResolvedPrincipals
from app.tools.base import ToolCall
from tests.test_agent_builder_crud_tools import (  # noqa: F401 - the autouse fixtures of update_agent
    _admin_caller,
    _builder_agent,
    _session_factory,
    _stub_manageable_gate,
    _stub_personal_bindings,
    _stub_writable_agent,
    update_audit,
    version_history,
)


def _person(name: str, user_id: uuid.UUID | None = None) -> Principal:
    return Principal("user", str(user_id or uuid.uuid4()), f"{name.title()} <{name}@example.com>")


def _people(monkeypatch, *people: Principal, lookups: list | None = None):
    async def _resolve(_db, entries, groups=()):
        if lookups is not None:
            lookups.append(list(entries))
        known = {p.label.split("<")[-1].rstrip(">"): p for p in people}
        return ResolvedPrincipals(
            users=[known[e] for e in entries if e in known],
            unknown_users=[e for e in entries if e not in known],
        )

    monkeypatch.setattr(share_principals, "resolve_principals", _resolve)


def _no_read_back(monkeypatch):
    import app.services.builtin_tools.agent_builder as agent_builder

    async def _lines(_db, entity):
        return [f"Owner: `{entity.user_id}`", f"Shared with people: {entity.shared_user_ids}"]

    monkeypatch.setattr(agent_builder, "_catalog_access_lines", _lines)


def _transfers(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    async def _transfer(_db, *, actor, entity, new_owner_id, entity_type, entity_name, request=None):
        calls.append({"actor": actor, "new_owner_id": new_owner_id, "entity_type": entity_type})
        entity.user_id = uuid.UUID(new_owner_id)
        return True

    monkeypatch.setattr(api_helpers, "apply_owner_transfer", _transfer)
    return calls


def _keeps(monkeypatch) -> list:
    calls: list = []

    async def _keep(_db, entity, former, *, keep):
        calls.append((former, keep))
        entity.shared_user_ids = [str(former)]
        entity.shared_user_permissions = {str(former): "config"}

    monkeypatch.setattr(api_helpers, "keep_former_owner_access", _keep)
    return calls


def _kb(**overrides):
    values = dict(
        id=uuid.uuid4(),
        name="Talent",
        description=None,
        tags=[],
        is_builtin=False,
        user_id=uuid.uuid4(),
        is_company_managed=False,
        access_restricted=False,
        shared_user_ids=None,
        shared_user_permissions=None,
        shared_group_ids=None,
        shared_group_permissions=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _integration(**overrides):
    values = dict(
        id=uuid.uuid4(),
        name="DocuSign",
        provider="docusign",
        auth_type="api_key",
        status="connected",
        user_id=uuid.uuid4(),
        is_company_managed=False,
        access_restricted=False,
        shared_group_ids=[],
        shared_group_permissions={},
        shared_user_ids=None,
        shared_user_permissions=None,
        access_token_enc=None,
        refresh_token_enc=None,
        token_expires_at=None,
        oauth_token_owner_id=None,
        oauth_share_acknowledged=False,
        credential_mode="shared",
        client_id_enc=None,
        client_secret_enc=None,
        api_key_enc="ENC(key)",
        extra_config_enc=None,
        authorize_url=None,
        token_url=None,
        uses_admin_oauth_credentials=False,
        tool_slug=None,
        is_builtin=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


async def _call(executor, name, **arguments):
    return await executor.execute_tool(ToolCall(id="call", name=name, arguments=arguments))


@pytest.fixture
def quiet_integration_side_effects(monkeypatch):
    """No account resync, no credential prune: the update's side effects outside the row."""
    import app.services.agent_accounts.listening as listening
    import app.services.integration_user_credentials as user_credentials

    async def _sync(_integration_id):
        return None

    async def _prune(_db, _integration):
        return 0

    monkeypatch.setattr(listening, "sync_integration_accounts", _sync)
    monkeypatch.setattr(user_credentials, "prune_unreachable_user_credentials", _prune)


def test_the_owner_and_people_arguments_are_declared():
    definitions, _ = build_agent_builder_tool(None, str(uuid.uuid4()))
    by_name = {d.name: d.input_schema["properties"] for d in definitions}
    common = {"owner", "keep_former_owner_access", "users", "users_permission", "binding_mode"}
    assert common <= set(by_name["update_integration"])
    assert common | {"shared_group_ids", "shared_group_permissions"} <= set(by_name["update_knowledge_base"])
    assert {"owner", "keep_former_owner_access"} <= set(by_name["update_agent"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "id_arg", "row"),
    [("update_integration", "integration_id", _integration), ("update_knowledge_base", "knowledge_base_id", _kb)],
)
async def test_a_non_admin_cannot_change_the_owner(monkeypatch, quiet_integration_side_effects, tool, id_arg, row):
    entity = row()
    before = entity.user_id
    _stub_manageable_gate(monkeypatch, entity=entity)
    _admin_caller(monkeypatch, is_admin=False)
    lookups: list = []
    _people(monkeypatch, _person("ada"), lookups=lookups)
    created: list = []
    monkeypatch.setattr(database, "async_session", _session_factory(created))
    _, executor = build_agent_builder_tool(SimpleNamespace(), str(before))

    result = await _call(executor, tool, **{id_arg: str(entity.id)}, owner="ada@example.com")

    assert "Only an administrator can change the owner" in result.content, result.content
    assert entity.user_id == before
    assert lookups == []
    assert all(session.commits == 0 for session in created)


@pytest.mark.asyncio
async def test_an_admin_transfers_a_knowledge_base_and_the_former_owner_keeps_access(monkeypatch):
    kb = _kb()
    former = kb.user_id
    ada = _person("ada")
    _stub_manageable_gate(monkeypatch, entity=kb)
    admin = _admin_caller(monkeypatch, is_admin=True)
    _people(monkeypatch, ada)
    _no_read_back(monkeypatch)
    calls = _transfers(monkeypatch)
    keeps = _keeps(monkeypatch)
    created: list = []
    monkeypatch.setattr(database, "async_session", _session_factory(created))
    _, executor = build_agent_builder_tool(SimpleNamespace(), str(admin.id))

    result = await _call(
        executor,
        "update_knowledge_base",
        knowledge_base_id=str(kb.id),
        owner="ada@example.com",
        keep_former_owner_access=True,
    )

    assert "updated: owner" in result.content and "Owner is now Ada <ada@example.com>" in result.content, result.content
    assert "The former owner keeps manage access." in result.content
    assert f"Owner: `{ada.id}`" in result.content  # read back
    assert calls == [{"actor": admin, "new_owner_id": ada.id, "entity_type": "knowledge_base"}]
    assert keeps == [(former, True)]
    assert sum(session.commits for session in created) == 1


@pytest.mark.asyncio
async def test_an_admin_transfers_an_integration_and_its_token_is_recorded_as_the_former_owners(
    monkeypatch, quiet_integration_side_effects
):
    integ = _integration()
    former = integ.user_id
    ada = _person("ada")
    _stub_manageable_gate(monkeypatch, entity=integ)
    admin = _admin_caller(monkeypatch, is_admin=True)
    _people(monkeypatch, ada)
    _no_read_back(monkeypatch)
    calls = _transfers(monkeypatch)
    keeps = _keeps(monkeypatch)
    recorded: list = []
    monkeypatch.setattr(
        integration_credentials,
        "record_token_owner_on_transfer",
        lambda integration, previous: recorded.append(previous),
    )
    created: list = []
    monkeypatch.setattr(database, "async_session", _session_factory(created))
    _, executor = build_agent_builder_tool(SimpleNamespace(), str(admin.id))

    result = await _call(executor, "update_integration", integration_id=str(integ.id), owner="ada@example.com")

    assert not result.is_error, result.content
    assert "Owner is now Ada <ada@example.com>" in result.content, result.content
    assert calls == [{"actor": admin, "new_owner_id": ada.id, "entity_type": "integration"}]
    assert recorded == [former]
    assert keeps == []  # not asked: the former owner keeps nothing
    assert sum(session.commits for session in created) == 1


@pytest.mark.asyncio
async def test_an_integration_is_shared_with_one_person_then_unshared(monkeypatch, quiet_integration_side_effects):
    owner = uuid.uuid4()
    integ = _integration(user_id=owner)
    muriel = _person("muriel")
    _stub_manageable_gate(monkeypatch, entity=integ)
    _admin_caller(monkeypatch, is_admin=False)
    _people(monkeypatch, muriel)
    _no_read_back(monkeypatch)
    writes: list = []

    async def _write(_db, target, body, *, partial, acting_user_id):
        assert acting_user_id == owner
        writes.append(body)
        target.shared_user_ids = body.shared_user_ids
        target.shared_user_permissions = body.shared_user_permissions

    monkeypatch.setattr(api_helpers, "apply_user_share_fields", _write)
    monkeypatch.setattr(database, "async_session", _session_factory([]))
    _, executor = build_agent_builder_tool(SimpleNamespace(), str(owner))

    shared = await _call(
        executor,
        "update_integration",
        integration_id=str(integ.id),
        users="muriel@example.com",
        users_permission="manage",
        binding_mode="add",
    )
    assert not shared.is_error, shared.content
    assert "users" in shared.content and "[manage]" in shared.content, shared.content
    assert integ.shared_user_ids == [muriel.id]
    assert integ.shared_user_permissions == {muriel.id: "config"}

    removed = await _call(
        executor,
        "update_integration",
        integration_id=str(integ.id),
        users=["muriel@example.com"],
        binding_mode="remove",
    )
    assert "Access removed: Muriel <muriel@example.com>" in removed.content, removed.content
    assert not integ.shared_user_ids
    assert len(writes) == 2


@pytest.mark.asyncio
async def test_update_agent_transfers_through_the_transfer_route_writer(monkeypatch):
    owner = uuid.uuid4()
    agent = _builder_agent(id=uuid.uuid4(), name="Helper", user_id=owner, is_company_managed=False)
    ada = _person("ada")
    _stub_writable_agent(monkeypatch, agent=agent)
    _admin_caller(monkeypatch, is_admin=True)
    _stub_personal_bindings(monkeypatch)
    _people(monkeypatch, ada)
    moved: list = []

    async def _transfer(_db, *, actor, agent, new_owner_id, keep_access):
        moved.append((new_owner_id, keep_access))
        agent.user_id = uuid.UUID(new_owner_id)
        return True

    monkeypatch.setattr(agents_api, "transfer_agent_owner", _transfer)
    created: list = []
    monkeypatch.setattr(database, "async_session", _session_factory(created))
    _, executor = build_agent_builder_tool(SimpleNamespace(), str(uuid.uuid4()))

    result = await _call(
        executor, "update_agent", agent_id=str(agent.id), owner="ada@example.com", keep_former_owner_access=True
    )

    assert not result.is_error, result.content
    assert "Owner is now Ada <ada@example.com>; the former owner keeps config access." in result.content, result.content
    assert moved == [(ada.id, True)]
    assert str(agent.user_id) == ada.id


@pytest.mark.asyncio
async def test_update_agent_refuses_a_transfer_by_someone_else_before_the_lookup(monkeypatch):
    agent = _builder_agent(id=uuid.uuid4(), name="Helper", user_id=uuid.uuid4(), is_company_managed=False)
    _stub_writable_agent(monkeypatch, agent=agent)
    _admin_caller(monkeypatch, is_admin=False)
    lookups: list = []
    _people(monkeypatch, _person("ada"), lookups=lookups)
    created: list = []
    monkeypatch.setattr(database, "async_session", _session_factory(created))
    _, executor = build_agent_builder_tool(SimpleNamespace(), str(uuid.uuid4()))

    result = await _call(executor, "update_agent", agent_id=str(agent.id), owner="ada@example.com")

    assert "Only the owner or an administrator can transfer agent" in result.content, result.content
    assert lookups == []
    assert all(session.commits == 0 for session in created)
