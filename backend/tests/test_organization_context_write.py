"""The ``organization_context`` write group (#11594): administrators only, enforced twice."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.builtin_tool_groups import BUILTIN_TOOL_GROUPS
from app.services.builtin_tools import (
    ADMIN_BOUND_BUILTIN_TOOL_IDS,
    ORGANIZATION_CONTEXT_WRITE_GROUP,
    ORGANIZATION_PROPOSAL_TOOL,
    ORGANIZATION_UPDATE_TOOL,
    build_organization_context_write_tools,
    offers_organization_context_write,
    refused_admin_bound_ids,
)
from app.services.builtin_tools import organization_context_write as module

# A fixed id: it is a parametrize value, and pytest-xdist workers must collect the same ids.
_ADMIN_ID = "00000000-0000-4000-8000-000000011594"


def _all_write_tools(**kwargs):
    """The profile group and the inventory group (#5188) together: one executor for the handlers here."""
    from app.tools.base import CallableToolExecutor

    defs, profile = build_organization_context_write_tools(**kwargs)
    kwargs.pop("include_proposal", None)
    inv_defs, inventory = module.build_inventory_write_tools(**kwargs)
    merged = CallableToolExecutor()
    for part, part_defs in ((profile, defs), (inventory, inv_defs)):
        for definition in part_defs:
            merged.register(definition.name, part.handler(definition.name))  # type: ignore[arg-type]
    return [*defs, *inv_defs], merged


def test_the_profile_group_is_retired_into_the_company_context():
    # #5222: no tile; a stored id is renamed to the inventory tile and never admin-bound.
    from app.services.builtin_tool_aliases import current_group_id

    assert all(g.id != ORGANIZATION_CONTEXT_WRITE_GROUP for g in BUILTIN_TOOL_GROUPS)
    assert current_group_id(ORGANIZATION_CONTEXT_WRITE_GROUP) == "inventory"
    assert ORGANIZATION_CONTEXT_WRITE_GROUP not in ADMIN_BOUND_BUILTIN_TOOL_IDS


def test_the_company_context_writes_offer_update_organization_and_refuse_a_non_admin_per_call():
    defs, executor = module.build_company_context_write_tools(user_id=_ADMIN_ID, caller_is_admin=False)
    assert [d.name for d in defs] == [ORGANIZATION_UPDATE_TOOL]
    assert executor.handler(ORGANIZATION_PROPOSAL_TOOL) is None
    admin_defs, _ = module.build_company_context_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    assert ORGANIZATION_UPDATE_TOOL in {d.name for d in admin_defs}


def test_the_registry_serves_the_bind_restriction_pickers_lock_on():
    from app.services.builtin_tool_groups import builtin_tool_groups_payload

    assert {g.id for g in BUILTIN_TOOL_GROUPS if g.bind_admin_only} == set(ADMIN_BOUND_BUILTIN_TOOL_IDS)
    payload = {entry["id"]: entry for entry in builtin_tool_groups_payload({})}
    assert payload["user_admin"]["bind_admin_only"] is True
    assert payload["inventory"]["bind_admin_only"] is False
    assert payload["platform"]["bind_admin_only"] is False


def test_the_group_carries_the_update_and_the_proposal_tools():
    defs, executor = build_organization_context_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    names = {d.name for d in defs}
    # The inventory writes are their own group since #5188 (test_agent_tool_domain_groups_5188.py).
    assert names == {
        ORGANIZATION_UPDATE_TOOL,
        ORGANIZATION_PROPOSAL_TOOL,
        module.ORGANIZATION_LIST_PROPOSALS_TOOL,
        module.ORGANIZATION_DECIDE_PROPOSAL_TOOL,
        module.ORGANIZATION_VERSIONS_TOOL,
        module.ORGANIZATION_RESTORE_TOOL,
        "reconcile_organization_with_opencrq",
        "link_tracked_organization_to_opencti",
    }
    assert all(d.source == f"builtin:{ORGANIZATION_CONTEXT_WRITE_GROUP}" for d in defs)
    assert executor.handler(ORGANIZATION_UPDATE_TOOL) is not None
    assert executor.handler(ORGANIZATION_PROPOSAL_TOOL) is not None


def test_the_proposal_tool_is_left_out_when_the_turn_already_has_it():
    defs, _ = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, include_proposal=False)
    names = [d.name for d in defs]
    assert ORGANIZATION_PROPOSAL_TOOL not in names
    assert names[0] == ORGANIZATION_UPDATE_TOOL


@pytest.mark.parametrize(
    ("bound", "user_id", "is_admin", "expected"),
    [
        (["organization_context"], _ADMIN_ID, True, True),
        (["organization_context"], _ADMIN_ID, False, False),
        (["organization_context"], None, True, False),
        (["web_search"], _ADMIN_ID, True, False),
        ([], _ADMIN_ID, True, False),
    ],
)
def test_the_group_is_offered_only_bound_and_to_a_known_administrator(bound, user_id, is_admin, expected):
    assert offers_organization_context_write(bound, acting_user_id=user_id, acting_is_admin=is_admin) is expected


@pytest.mark.asyncio
async def test_a_non_admin_call_is_refused_and_writes_nothing(monkeypatch):
    from app.services import organization_context_proposals as proposals

    async def _must_not_run(*_args, **_kwargs):  # pragma: no cover - the refusal comes first
        raise AssertionError("apply_changes reached for a non-administrator")

    monkeypatch.setattr(proposals, "apply_changes", _must_not_run)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=False)
    answer = await executor.handler(ORGANIZATION_UPDATE_TOOL)(changes=[{"field": "software", "value": []}])
    assert answer == module.REFUSAL


@pytest.mark.asyncio
async def test_an_unknown_identity_is_refused(monkeypatch):
    _, executor = _all_write_tools(user_id=None, caller_is_admin=True)
    answer = await executor.handler(ORGANIZATION_UPDATE_TOOL)(changes=[{"field": "software", "value": []}])
    assert answer == module.REFUSAL


@pytest.mark.asyncio
async def test_a_role_taken_away_since_the_turn_began_is_refused_at_the_call(monkeypatch):
    """The executor reads the person again: an administrator no more is refused."""
    from app.core import database
    from app.services import organization_context_proposals as proposals

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, _model, _id):
            return SimpleNamespace(id=_id, is_admin=False)

    async def _must_not_run(*_args, **_kwargs):  # pragma: no cover
        raise AssertionError("apply_changes reached for a former administrator")

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(proposals, "apply_changes", _must_not_run)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    answer = await executor.handler(ORGANIZATION_UPDATE_TOOL)(changes=[{"field": "software", "value": []}])
    assert answer == module.REFUSAL


@pytest.mark.asyncio
async def test_an_administrator_call_saves_a_version_and_an_audit_entry(monkeypatch):
    from app.core import database
    from app.services import audit
    from app.services import organization_context_proposals as proposals

    calls: dict = {}

    class _Session:
        committed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, _model, _id):
            return SimpleNamespace(id=_id, is_admin=True)

        async def commit(self):
            _Session.committed = True

    async def _apply(db, **kwargs):
        calls["apply"] = kwargs
        return {"organization_id": str(uuid.uuid4()), "organization": "Acme", "version": 4, "fields": ["software"]}

    async def _log_audit(db, **kwargs):
        calls["audit"] = kwargs

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(proposals, "apply_changes", _apply)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, agent_name="Ops agent")
    changes = [{"field": "software", "value": [{"name": "Postgres"}], "basis": "the admin said so"}]
    answer = await executor.handler(ORGANIZATION_UPDATE_TOOL)(changes=changes)
    assert answer.startswith("Saved version 4 of the profile of Acme: software.")
    assert calls["apply"]["author_user_id"] == uuid.UUID(_ADMIN_ID)
    assert calls["apply"]["agent_name"] == "Ops agent"
    assert calls["apply"]["changes"] == changes
    assert calls["audit"]["entity_type"] == "organization_context"
    assert calls["audit"]["details"]["agent"] == "Ops agent"
    assert _Session.committed


@pytest.mark.asyncio
async def test_a_validation_error_is_returned_and_nothing_is_saved(monkeypatch):
    from app.core import database
    from app.services import organization_context_proposals as proposals

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, _model, _id):
            return SimpleNamespace(id=_id, is_admin=True)

        async def commit(self):  # pragma: no cover
            raise AssertionError("committed after a refusal")

    async def _apply(db, **kwargs):
        raise proposals.ProposalError("software: not a field of this organization's profile.")

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(proposals, "apply_changes", _apply)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    answer = await executor.handler(ORGANIZATION_UPDATE_TOOL)(changes=[{"field": "nope", "value": 1}])
    assert answer.startswith("Not saved: software")


class _SyncSession:
    """An async session double for the sync tools: an administrator, one stored sync."""

    def __init__(self, *, admin: bool = True, stored=None):
        self.admin, self.stored, self.added, self.committed = admin, stored, [], False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, model, _id):
        if model.__name__ == "User":
            return SimpleNamespace(id=_id, is_admin=self.admin, email="admin@example.com")
        return self.stored if self.stored is not None and self.stored.id == _id else None

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        for row in self.added:
            row.id = row.id or uuid.uuid4()

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_software_rows_with_an_asset_id_attach_and_detach_by_hand(monkeypatch):  # #4025
    import json

    from app.core import database
    from app.services import audit, organization_asset_store
    from app.services import organization_software_store as software_store

    session = _SyncSession()
    org, asset, soft_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    calls: list = []

    async def _built(_db, *_a):
        return org

    async def _attach(_db, organization_id, asset_id, **kwargs):
        calls.append(("attach", organization_id, asset_id, kwargs["product"], kwargs["version"]))
        return {
            "software_id": str(soft_id),
            "asset_id": str(asset_id),
            "version": kwargs["version"],
            "added": True,
            "created": True,
        }

    async def _by_name(_db, _org, vendor, product):
        return SimpleNamespace(id=soft_id)

    async def _detach(_db, _org, software_id, asset_id, *, version):
        calls.append(("detach", software_id, asset_id, version))
        return 1

    async def _rebuild(_db, _org):
        calls.append(("rebuild",))
        return 0

    async def _log_audit(db, **kwargs):
        calls.append(("audit", kwargs["entity_name"]))

    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(organization_asset_store, "ensure_built", _built)
    monkeypatch.setattr(organization_asset_store, "rebuild_from_profile", _rebuild)
    monkeypatch.setattr(software_store, "attach_software_by_name", _attach)
    monkeypatch.setattr(software_store, "software_by_name", _by_name)
    monkeypatch.setattr(software_store, "detach_software", _detach)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, agent_name="Ops")
    upsert = executor.handler(module.ORGANIZATION_UPSERT_ROWS_TOOL)
    rows = [
        {"asset_id": str(asset), "vendor": "Elastic", "product": "Kibana", "version": "8.15.0"},
        {"asset_id": str(asset), "vendor": "Elastic", "product": "Kibana", "version": "8.14.0", "detach": True},
    ]
    preview = json.loads(await upsert(section="software", source="manual", rows=rows))
    assert preview["applied"] is False and [p["action"] for p in preview["planned"]] == ["attach", "detach"]
    assert calls == [] and not session.committed
    mixed = await upsert(section="software", source="manual", rows=[rows[0], {"product": "Nginx"}], apply=True)
    assert mixed.startswith("Not saved: send the rows with an asset_id")
    applied = json.loads(await upsert(section="software", source="manual", rows=rows, apply=True))
    assert applied["applied"] is True and len(applied["rows"]) == 2
    assert calls == [
        ("attach", org, asset, "Kibana", "8.15.0"),
        ("detach", soft_id, asset, "8.14.0"),
        ("rebuild",),
        ("audit", "software"),
    ]
    assert session.committed


@pytest.mark.asyncio
async def test_the_sync_tools_refuse_a_former_administrator(monkeypatch):
    from app.core import database

    monkeypatch.setattr(database, "async_session", lambda: _SyncSession(admin=False))
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    assert await executor.handler(module.ORGANIZATION_LIST_SYNCS_TOOL)() == module.REFUSAL
    assert await executor.handler(module.ORGANIZATION_CREATE_SYNC_TOOL)(section="assets", source="opencti") == (
        module.REFUSAL
    )
    assert await executor.handler(module.ORGANIZATION_RUN_SYNC_TOOL)(sync_id=str(uuid.uuid4())) == module.REFUSAL
    assert (
        await executor.handler(module.ORGANIZATION_UPDATE_SYNC_TOOL)(sync_id=str(uuid.uuid4()), remove_gone=False)
        == module.REFUSAL
    )


def _stored_sync(**overrides):
    values = {
        "id": uuid.uuid4(),
        "section": "assets",
        "source": "opencti",
        "filters": {"label": ["primary-asset"]},
        "batch_type": "servers",
        "remove_gone": True,
        "excluded_external_ids": ["x-1"],
        "direction": "inbound",
        "outbound_ids": {},
        "frequency": "weekly",
        "hour": 7,
        "minute": 15,
        "weekday": 2,
        "timezone": "Europe/Paris",
        "enabled": True,
        "owner_user_id": uuid.uuid4(),
        "paused_reason": "token expired",
        "next_run_at": None,
        "last_run_at": None,
        "last_result": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_update_sync_changes_only_the_fields_passed_and_keeps_the_rest(monkeypatch):
    import json

    from app.core import database
    from app.services import audit

    stored = _stored_sync()
    run_as = stored.owner_user_id
    session = _SyncSession(stored=stored)
    audits: list = []

    async def _log_audit(db, **kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, agent_name="Ops")
    answer = json.loads(
        await executor.handler(module.ORGANIZATION_UPDATE_SYNC_TOOL)(sync_id=str(stored.id), remove_gone=False)
    )
    assert answer["saved"] is True
    assert answer["notice"] == module.SHARED_CONTEXT_NOTICE
    assert stored.remove_gone is False
    # Every field not passed keeps its stored value.
    assert stored.filters == {"label": ["primary-asset"]}
    assert stored.batch_type == "servers"
    assert stored.excluded_external_ids == ["x-1"]
    assert (stored.section, stored.source, stored.direction) == ("assets", "opencti", "inbound")
    assert (stored.frequency, stored.hour, stored.minute, stored.weekday) == ("weekly", 7, 15, 2)
    assert stored.timezone == "Europe/Paris" and stored.enabled is True
    # #2650: a module sync keeps the user it runs as; saving it again never moves it to the saving admin.
    assert stored.owner_user_id == run_as
    assert stored.paused_reason == "" and stored.next_run_at is not None
    assert session.committed and not session.added
    assert audits[0]["action"] == "update"
    assert audits[0]["details"]["changed"] == ["remove_gone"]
    assert audits[0]["details"]["agent"] == "Ops"


@pytest.mark.asyncio
async def test_update_sync_changes_the_schedule_and_filters_it_is_given(monkeypatch):
    from app.core import database
    from app.services import audit

    async def _log_audit(db, **kwargs):
        return None

    stored = _stored_sync()
    session = _SyncSession(stored=stored)
    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    await executor.handler(module.ORGANIZATION_UPDATE_SYNC_TOOL)(
        sync_id=str(stored.id), filters={"label": ["dmz"]}, frequency="daily", hour=3, enabled=False
    )
    assert stored.filters == {"label": ["dmz"]}
    assert (stored.frequency, stored.hour, stored.minute) == ("daily", 3, 15)
    assert stored.enabled is False and stored.next_run_at is None
    assert stored.remove_gone is True and stored.batch_type == "servers"


@pytest.mark.asyncio
async def test_update_sync_refuses_and_writes_nothing(monkeypatch):
    from app.core import database

    stored = _stored_sync()
    session = _SyncSession(stored=stored)
    monkeypatch.setattr(database, "async_session", lambda: session)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    handler = executor.handler(module.ORGANIZATION_UPDATE_SYNC_TOOL)
    assert (await handler(sync_id="nope", remove_gone=False)).startswith("Not saved: sync_id")
    assert (await handler(sync_id=str(stored.id))).startswith("Not saved: pass at least one field")
    missing = await handler(sync_id=str(uuid.uuid4()), remove_gone=False)
    assert missing.startswith("Not saved: no sync")
    refused = await handler(sync_id=str(stored.id), timezone="Mars/Olympus")
    assert refused.startswith("Not saved: unknown time zone")
    assert not session.committed


@pytest.mark.asyncio
async def test_create_sync_saves_the_rest_definition_owned_by_the_administrator(monkeypatch):
    import json

    from app.core import database
    from app.services import audit, module_run_as
    from app.services import organization_context_sync as osync

    session = _SyncSession()
    audits: list = []
    chosen: list = []

    async def _log_audit(db, **kwargs):
        audits.append(kwargs)

    async def _no_global(_db):
        return False

    async def _resolve(_db, *, actor, raw, providers):
        chosen.append((raw, providers))
        return uuid.UUID(str(raw))

    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    monkeypatch.setattr(osync, "global_sync_exists", _no_global)
    monkeypatch.setattr(module_run_as, "resolve", _resolve)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, agent_name="Ops")
    handler = executor.handler(module.ORGANIZATION_CREATE_SYNC_TOOL)
    # #2650: a module sync without run_as is refused, nothing written.
    _resolve_missing = module_run_as.RunAsRefusedError(400, module_run_as.missing_choice_refusal(["opencti"]))

    async def _refuse(_db, *, actor, raw, providers):
        if raw in (None, ""):
            raise _resolve_missing
        return await _resolve(_db, actor=actor, raw=raw, providers=providers)

    monkeypatch.setattr(module_run_as, "resolve", _refuse)
    refused = await handler(section="assets", source="opencti")
    assert refused.startswith("Not saved: Choose who XTM One acts as in")
    assert not session.added and not session.committed
    answer = json.loads(
        await handler(
            section="assets",
            source="opencti",
            frequency="weekly",
            hour=7,
            weekday=2,
            timezone="Europe/Paris",
            run_as="me",
        )
    )
    assert chosen == [(uuid.UUID(_ADMIN_ID), ["opencti"])]
    assert answer["saved"] is True
    assert answer["notice"] == module.SHARED_CONTEXT_NOTICE
    row = session.added[0]
    assert row.owner_user_id == uuid.UUID(_ADMIN_ID)
    assert (row.section, row.source, row.frequency, row.hour, row.weekday) == ("assets", "opencti", "weekly", 7, 2)
    assert row.paused_reason == "" and row.next_run_at is not None
    assert session.committed
    assert audits[0]["entity_type"] == "organization_context_sync"
    assert audits[0]["details"]["agent"] == "Ops"


@pytest.mark.asyncio
async def test_create_sync_refuses_what_the_scheduler_could_not_run(monkeypatch):
    from app.core import database
    from app.services import module_run_as

    async def _resolve(_db, *, actor, raw, providers):
        return uuid.UUID(str(raw))

    session = _SyncSession()
    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(module_run_as, "resolve", _resolve)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    answer = await executor.handler(module.ORGANIZATION_CREATE_SYNC_TOOL)(
        section="assets", source="opencti", timezone="Mars/Olympus", run_as="me"
    )
    assert answer.startswith("Not saved: unknown time zone")
    assert not session.committed and not session.added


def _queued_sync(**overrides):
    values = dict(
        id=uuid.uuid4(),
        section="assets",
        source="opencti",
        filters={},
        remove_gone=False,
        frequency="daily",
        hour=6,
        minute=0,
        weekday=0,
        timezone="UTC",
        enabled=True,
        paused_reason="",
        next_run_at=None,
        last_run_at=None,
        last_result=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _run_sync_env(monkeypatch, stored, *, lock_left=None, busy=False):
    """The run tool wired to a double session; the import itself must never run in the call (#4190)."""
    from app.core import database
    from app.services import audit
    from app.services import organization_context_sync as osync

    session = _SyncSession(stored=stored)
    audits: list = []

    async def _must_not_run(*_a, **_k):  # pragma: no cover - the tool queues, the scheduler runs
        raise AssertionError("the sync ran inside the tool call")

    async def _left(_sync_id):
        return lock_left

    async def _busy(_db):
        return busy

    async def _log_audit(_db, **kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(osync, "run_now", _must_not_run)
    monkeypatch.setattr(osync, "run_sync", _must_not_run)
    monkeypatch.setattr(osync, "lock_seconds_left", _left)
    monkeypatch.setattr(osync, "assets_busy", _busy)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, agent_name="Ops")
    return session, audits, executor.handler(module.ORGANIZATION_RUN_SYNC_TOOL)


@pytest.mark.asyncio
async def test_run_sync_queues_the_stored_sync_and_returns_at_once(monkeypatch):  # #4190
    import json
    import time
    from datetime import UTC, datetime

    stored = _queued_sync()
    session, audits, run = _run_sync_env(monkeypatch, stored)
    started = time.monotonic()
    answer = json.loads(await run(sync_id=str(stored.id)))
    assert time.monotonic() - started < 5
    assert answer["queued"] is True and answer["poll_with"] == module.ORGANIZATION_LIST_SYNCS_TOOL
    assert "busy" not in answer
    assert answer["notice"] == module.SHARED_CONTEXT_NOTICE
    # The scheduler's next tick runs it: next_run_at is now, the outcome lands on last_run_at / last_result.
    assert stored.next_run_at is not None and stored.next_run_at <= datetime.now(UTC)
    assert answer["sync"]["next_run_at"] == str(stored.next_run_at)
    assert session.committed
    assert [a["entity_type"] for a in audits] == ["organization_context_sync"]
    missing = await run(sync_id=str(uuid.uuid4()))
    assert missing.startswith("Not run: no sync")
    assert (await run(sync_id="nope")).startswith("Not run:")


@pytest.mark.asyncio
async def test_run_sync_says_skipped_with_the_lock_time_left_when_the_same_sync_runs(monkeypatch):  # #4190
    import json

    stored = _queued_sync()
    session, _audits, run = _run_sync_env(monkeypatch, stored, lock_left=420)
    answer = json.loads(await run(sync_id=str(stored.id)))
    assert answer["queued"] is False
    assert answer["skipped"] == "another run of this sync is in progress"
    assert answer["retry_after_seconds"] == 420
    assert stored.next_run_at is None and not session.committed


@pytest.mark.asyncio
async def test_run_sync_names_busy_when_another_writer_holds_the_asset_lock(monkeypatch):  # #4190
    import json

    from app.services.organization_asset_records import BUSY_MESSAGE

    stored = _queued_sync()
    session, _audits, run = _run_sync_env(monkeypatch, stored, busy=True)
    answer = json.loads(await run(sync_id=str(stored.id)))
    assert answer["queued"] is True and answer["busy"] == BUSY_MESSAGE
    assert session.committed


@pytest.mark.asyncio
async def test_run_sync_refuses_a_paused_sync_with_its_reason(monkeypatch):  # #4190
    stored = _queued_sync(paused_reason="Choose who this sync runs as.")
    session, _audits, run = _run_sync_env(monkeypatch, stored)
    answer = await run(sync_id=str(stored.id))
    assert answer.startswith("Not run: Choose who this sync runs as.")
    assert stored.next_run_at is None and not session.committed


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        ("busy", "Not queued: busy, another writer of this organization's assets is running"),
        (TimeoutError("read timed out"), "Not queued: a transient error (TimeoutError); retry in a few minutes."),
        (KeyError("x"), "Error: the sync could not be queued (KeyError)."),
    ],
)
def test_run_sync_failures_name_their_cause(exc, expected):  # #4190
    from app.services.organization_asset_records import OrganizationAssetsBusyError

    raised = OrganizationAssetsBusyError(uuid.uuid4()) if exc == "busy" else exc
    assert module._run_sync_failure(raised).startswith(expected)


def test_every_import_sync_and_write_tool_states_the_shared_context() -> None:  # #11994
    defs, _ = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    by_name = {d.name: d.description for d in defs}
    warned = {
        ORGANIZATION_UPDATE_TOOL,
        ORGANIZATION_PROPOSAL_TOOL,
        module.ORGANIZATION_UPSERT_ROWS_TOOL,
        module.ORGANIZATION_IMPORT_TOOL,
        module.ORGANIZATION_CREATE_SYNC_TOOL,
        module.ORGANIZATION_RUN_SYNC_TOOL,
        module.ORGANIZATION_UPDATE_SYNC_TOOL,
        module.ORGANIZATION_RESTORE_TOOL,
        "reconcile_organization_with_opencrq",
    }
    for name in warned:
        assert by_name[name].endswith(module.SHARED_CONTEXT_CLAUSE), name
    for fact in ("your access", "segregation and markings not kept", "every user and agent"):
        assert fact in module.SHARED_CONTEXT_CLAUSE
    for fact in ("permissions of the person", "segregation", "markings", "every user and every agent", "only"):
        assert fact in module.SHARED_CONTEXT_NOTICE


@pytest.mark.asyncio
async def test_the_import_preview_carries_the_shared_context_notice(monkeypatch):  # #11994
    import json

    from app.core import database
    from app.services import organization_context_import as imp

    plan = SimpleNamespace(error=None, new=[], updated=[], profile=None, as_dict=lambda: {"counts": {"new": 0}})

    async def _preview(_db, **_kwargs):
        return plan, 4

    monkeypatch.setattr(database, "async_session", lambda: _SyncSession())
    monkeypatch.setattr(imp, "preview_import", _preview)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    answer = json.loads(await executor.handler(module.ORGANIZATION_IMPORT_TOOL)(section="assets", source="opencti"))
    assert answer["applied"] is False
    assert answer["notice"] == module.SHARED_CONTEXT_NOTICE


def _proposal_row(**overrides):
    row = SimpleNamespace(
        id=uuid.uuid4(),
        kind="fields",
        organization_id=uuid.uuid4(),
        status="pending",
        proposals=[{"field": "software", "value": [{"product": "Postgres"}], "basis": "chat"}],
        based_on_version=13,
        author_user_id=None,
        created_at="2026-11-17T08:00:00Z",
    )
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


class _ProposalSession(_SyncSession):
    """The sync double, with a stored proposal read under a row lock."""

    async def get(self, model, _id, with_for_update=False):
        if model.__name__ == "OrganizationContextProposal":
            self.locked = with_for_update
            return self.stored if self.stored is not None and self.stored.id == _id else None
        return await super().get(model, _id)


@pytest.mark.asyncio
async def test_the_proposal_tools_refuse_a_former_administrator(monkeypatch):  # #475
    from app.core import database
    from app.services import organization_context_proposals as proposals

    async def _must_not_run(*_args, **_kwargs):  # pragma: no cover - the refusal comes first
        raise AssertionError("a proposal was read or decided for a non-administrator")

    monkeypatch.setattr(database, "async_session", lambda: _ProposalSession(admin=False))
    monkeypatch.setattr(proposals, "list_proposals", _must_not_run)
    monkeypatch.setattr(proposals, "decide", _must_not_run)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    assert await executor.handler(module.ORGANIZATION_LIST_PROPOSALS_TOOL)() == module.REFUSAL
    decide = executor.handler(module.ORGANIZATION_DECIDE_PROPOSAL_TOOL)
    assert await decide(proposal_id=str(uuid.uuid4()), accept=[]) == module.REFUSAL
    _, refused = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=False)
    assert await refused.handler(module.ORGANIZATION_LIST_PROPOSALS_TOOL)() == module.REFUSAL


@pytest.mark.asyncio
async def test_list_proposals_answers_the_stored_proposals(monkeypatch):  # #475
    import json

    from app.core import database
    from app.services import organization_context_proposals as proposals

    row = _proposal_row()
    asked: list = []

    async def _list(_db, *, status, limit):
        asked.append((status, limit))
        return [row]

    monkeypatch.setattr(database, "async_session", lambda: _ProposalSession())
    monkeypatch.setattr(proposals, "list_proposals", _list)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    answer = json.loads(await executor.handler(module.ORGANIZATION_LIST_PROPOSALS_TOOL)(status="pending", limit=5))
    assert asked == [("pending", 5)]
    assert answer["proposals"][0]["id"] == str(row.id)
    assert answer["proposals"][0]["entries"][0]["field"] == "software"
    assert answer["proposals"][0]["based_on_version"] == 13
    bad = await executor.handler(module.ORGANIZATION_LIST_PROPOSALS_TOOL)(status="stale")
    assert bad.startswith("Not read: status is one of pending")


@pytest.mark.asyncio
async def test_decide_rejects_with_an_empty_accept_and_writes_an_audit_entry(monkeypatch):  # #475
    import json

    from app.core import database
    from app.services import audit
    from app.services import organization_context_proposals as proposals

    row = _proposal_row()
    session = _ProposalSession(stored=row)
    calls: dict = {}

    async def _decide(_db, proposal, *, admin_user_id, accept):
        calls["decide"] = (proposal.id, admin_user_id, accept)
        return {"status": "rejected", "version": None, "created": []}

    async def _log_audit(_db, **kwargs):
        calls["audit"] = kwargs

    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(proposals, "decide", _decide)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, agent_name="Ops")
    answer = json.loads(
        await executor.handler(module.ORGANIZATION_DECIDE_PROPOSAL_TOOL)(proposal_id=str(row.id), accept=[])
    )
    assert answer == {"proposal_id": str(row.id), "status": "rejected", "version": None, "created": []}
    assert calls["decide"] == (row.id, uuid.UUID(_ADMIN_ID), [])
    assert session.locked is True
    assert calls["audit"]["entity_type"] == "organization_context_proposal"
    assert calls["audit"]["details"]["agent"] == "Ops"
    assert session.committed


@pytest.mark.asyncio
async def test_decide_names_a_refusal_and_commits_nothing(monkeypatch):  # #475
    from app.core import database
    from app.services import organization_context_proposals as proposals

    row = _proposal_row(status="accepted")
    session = _ProposalSession(stored=row)

    async def _decide(_db, proposal, **_kwargs):
        raise proposals.ProposalError(f"This proposal is already {proposal.status}.")

    monkeypatch.setattr(database, "async_session", lambda: session)
    monkeypatch.setattr(proposals, "decide", _decide)
    _, executor = _all_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    decide = executor.handler(module.ORGANIZATION_DECIDE_PROPOSAL_TOOL)
    assert await decide(proposal_id=str(row.id), accept=[]) == "Not decided: This proposal is already accepted."
    assert not session.committed
    assert (await decide(proposal_id=str(uuid.uuid4()), accept=[])).startswith("Not decided: no proposal")
    assert (await decide(proposal_id="nope", accept=[])).startswith("Not decided: proposal_id")


def test_binding_by_a_non_admin_is_refused_and_an_admin_may_bind():
    # user_admin stays bound by an administrator; the retired organization_context id is not (#5222).
    assert refused_admin_bound_ids(["user_admin", "web_search"], caller_is_admin=False) == ["user_admin"]
    assert refused_admin_bound_ids(["organization_context", "inventory"], caller_is_admin=False) == []
    assert refused_admin_bound_ids(["user_admin"], caller_is_admin=True) == []
    # A save that keeps a group an administrator already bound is not a new binding.
    assert refused_admin_bound_ids(["user_admin"], before=["user_admin"], caller_is_admin=False) == []


def test_the_agents_api_refuses_a_non_admin_binding():
    from app.api.v1.agents import _admin_bound_or_403

    with pytest.raises(HTTPException) as exc:
        _admin_bound_or_403(SimpleNamespace(is_admin=False), ["user_admin"])
    assert exc.value.status_code == 403
    # The backstop names the card in plain words, never the internal id.
    assert "user_admin" not in exc.value.detail
    _admin_bound_or_403(SimpleNamespace(is_admin=True), ["user_admin"])
    _admin_bound_or_403(SimpleNamespace(is_admin=False), ["web_search", "inventory"])
    _admin_bound_or_403(SimpleNamespace(is_admin=False), ["user_admin"], before=["user_admin"])


def test_the_built_in_proposal_agents_keep_their_offer():
    from app.services.builtin_tools import offers_organization_proposals

    assert offers_organization_proposals("ctem-assistant", is_builtin=True, caller_is_admin=True)
    assert offers_organization_proposals("platform-health", is_builtin=True, caller_is_admin=True)
    assert not offers_organization_proposals("ctem-assistant", is_builtin=True, caller_is_admin=False)
