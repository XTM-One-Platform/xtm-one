"""The organization profile as one row: the revision lock and the audit entry of a save (#5187).

The version history, the restore tools and ``based_on_version`` were removed
with #5187: a save names the ``revision`` it read and is refused (409) when
another save came in between; each save writes one audit entry naming its
author and the fields it changed. The OpenCRQ reconcile tool (#1676) is kept.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app.services import organization_context as org_context
from app.services.builtin_tools import build_organization_context_write_tools
from app.services.builtin_tools import organization_context_write as module

_ADMIN_ID = "00000000-0000-4000-8000-000000005187"


class _Session:
    """An async session double: an administrator (or not), commits counted."""

    def __init__(self, *, admin: bool = True):
        self.admin, self.commits = admin, 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, _model, _id):
        return SimpleNamespace(id=_id, is_admin=self.admin)

    async def commit(self):
        self.commits += 1


def _tools(monkeypatch, session):
    from app.core import database

    monkeypatch.setattr(database, "async_session", lambda: session)
    _, executor = build_organization_context_write_tools(user_id=_ADMIN_ID, caller_is_admin=True, agent_name="Ops")
    return executor


def test_no_revision_named_skips_the_check() -> None:
    org_context.check_revision(None, SimpleNamespace(revision=7))
    org_context.check_revision(None, None)


def test_the_revision_read_passes_and_a_stale_one_is_refused_with_both_numbers() -> None:
    org_context.check_revision(7, SimpleNamespace(revision=7))
    with pytest.raises(org_context.StaleRevisionError) as caught:
        org_context.check_revision(6, SimpleNamespace(revision=7))
    assert caught.value.current == 7
    assert "revision 6" in str(caught.value) and "revision 7" in str(caught.value)


def test_revision_zero_asks_for_a_profile_never_saved() -> None:
    org_context.check_revision(0, None)
    with pytest.raises(org_context.StaleRevisionError):
        org_context.check_revision(0, SimpleNamespace(revision=1))


def test_the_changed_fields_are_the_top_level_fields_that_differ() -> None:
    before = {"sector": "Retail", "regions": ["FR"], "size": "51-250"}
    after = {"sector": "Finance", "regions": ["FR"], "currency": "EUR"}
    assert org_context.changed_fields(before, after) == ["currency", "sector", "size"]
    assert org_context.changed_fields(None, {"sector": "Retail"}) == ["sector"]
    assert org_context.changed_fields(after, dict(after)) == []


class _AuditDb:
    def __init__(self, user):
        self.user = user

    async def get(self, _model, _id):
        return self.user


@pytest.mark.asyncio
async def test_a_save_writes_one_audit_entry_with_the_author_and_the_fields(monkeypatch) -> None:
    from app.services import audit

    entries: list[dict] = []

    async def _log(_db, **kwargs):
        entries.append(kwargs)

    monkeypatch.setattr(audit, "log_audit", _log)
    author = SimpleNamespace(id=uuid.uuid4())
    row = SimpleNamespace(organization_id=uuid.uuid4(), revision=3, profile={"name": "Acme", "sector": "Finance"})
    await org_context._audit_save(
        _AuditDb(author), row, {"name": "Acme", "sector": "Retail"}, author_user_id=author.id, source="form", summary=""
    )
    assert len(entries) == 1
    entry = entries[0]
    assert entry["user"] is author and entry["action"] == "update"
    assert entry["entity_type"] == "organization_profile" and entry["entity_id"] == row.organization_id
    assert entry["details"] == {"revision": 3, "source": "form", "fields": ["sector"]}
    assert "revision 3" in entry["summary"] and "sector" in entry["summary"]


@pytest.mark.asyncio
async def test_a_save_that_changes_nothing_or_has_no_author_writes_no_entry(monkeypatch) -> None:
    from app.services import audit

    entries: list[dict] = []

    async def _log(_db, **kwargs):
        entries.append(kwargs)

    monkeypatch.setattr(audit, "log_audit", _log)
    author = SimpleNamespace(id=uuid.uuid4())
    row = SimpleNamespace(organization_id=uuid.uuid4(), revision=2, profile={"sector": "Retail"})
    await org_context._audit_save(
        _AuditDb(author), row, {"sector": "Retail"}, author_user_id=author.id, source="form", summary=""
    )
    await org_context._audit_save(_AuditDb(author), row, {}, author_user_id=None, source="import", summary="")
    assert entries == []


@pytest.mark.asyncio
async def test_update_passes_the_revision_it_read_to_apply_changes(monkeypatch) -> None:
    from app.services import audit
    from app.services import organization_profile_changes as changes

    seen: dict = {}

    async def _apply(db, **kwargs):
        seen.update(kwargs)
        return {"organization_id": str(uuid.uuid4()), "organization": "Acme", "revision": 5, "fields": ["sector"]}

    async def _log_audit(db, **kwargs):
        return None

    monkeypatch.setattr(changes, "apply_changes", _apply)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    executor = _tools(monkeypatch, _Session())
    await executor.handler(module.ORGANIZATION_UPDATE_TOOL)(changes=[{"field": "sector", "value": "x"}], revision=4)
    assert seen["revision"] == 4


@pytest.mark.asyncio
async def test_apply_changes_refuses_a_stale_revision_before_any_write(monkeypatch) -> None:
    from app.services import organization_profile_changes as changes
    from app.services import organizations as orgs

    target = SimpleNamespace(id=uuid.uuid4(), name="Acme", role="primary")

    async def _resolve(db, name):
        return target

    async def _current(db, organization_id=None):
        return SimpleNamespace(revision=6, profile={})

    async def _save(*_args, **_kwargs):  # pragma: no cover - the refusal comes first
        raise AssertionError("saved on a stale revision")

    monkeypatch.setattr(orgs, "resolve", _resolve)
    monkeypatch.setattr(org_context, "current_version", _current)
    monkeypatch.setattr(org_context, "save_version", _save)
    with pytest.raises(changes.ProfileChangeError, match="changed since revision 5"):
        await changes.apply_changes(
            None,  # type: ignore[arg-type]
            author_user_id=uuid.UUID(_ADMIN_ID),
            changes=[{"field": "sector", "value": "x"}],
            revision=5,
        )


@pytest.mark.asyncio
async def test_a_non_administrator_reconciles_nothing(monkeypatch) -> None:
    executor = _tools(monkeypatch, _Session(admin=False))
    assert await executor.handler("reconcile_organization_with_opencrq")() == module.REFUSAL


@pytest.mark.asyncio
async def test_the_opencrq_reconcile_runs_the_service_dry_first(monkeypatch) -> None:
    from app.services import organization_context_opencrq as opencrq
    from app.services.organization_context_agent_tools import OPENCRQ_RECONCILE_TOOL

    seen: list = []

    async def _run_sync(db, **kwargs):
        seen.append(kwargs)
        if kwargs["tenant_id"] == "gone":
            return None, ["OpenCRQ cannot be read"]
        return SimpleNamespace(summary=lambda: {"linked": []}), []

    async def _current(db, organization_id=None):
        return SimpleNamespace(version=4)

    monkeypatch.setattr(opencrq, "run_sync", _run_sync)
    monkeypatch.setattr(org_context, "current_version", _current)
    executor = _tools(monkeypatch, _Session())
    reconcile = executor.handler(OPENCRQ_RECONCILE_TOOL)
    dry = json.loads(await reconcile())
    assert dry == {"applied": False, "plan": {"linked": []}, "errors": [], "version": 4}
    assert seen[-1]["apply"] is False and seen[-1]["user_id"] == uuid.UUID(_ADMIN_ID)
    applied = json.loads(await reconcile(apply=True, min_criticality="medium"))
    assert applied["applied"] is True and seen[-1]["min_criticality"] == "medium"
    assert (await reconcile(tenant_id="gone")) == "Not run: OpenCRQ cannot be read"
    calls = len(seen)
    assert (await reconcile(min_criticality="extreme")).startswith("Not run: min_criticality")
    assert len(seen) == calls
