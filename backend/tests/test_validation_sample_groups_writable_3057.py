"""An agent sets the validation sample groups through ``update_organization_context`` (#3057).

The field of #3023 was writable from CTEM > Inventory only. It is now a
settable path of the primary profile, with the card's rule: each group must be
an OpenAEV asset group the organization's inventory holds. The tool result
reads the saved groups back with their inventory member counts. No database:
the profile reads, the save and the inventory counts are doubles.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services import ctem_validation_scopes as scopes
from app.services import organization_context as org_context
from app.services import organization_context_proposals as proposals
from app.services import organizations as orgs
from app.services.builtin_tools import ORGANIZATION_UPDATE_TOOL, build_organization_context_write_tools

PRIMARY = SimpleNamespace(role="primary", id=uuid.UUID("00000000-0000-4000-8000-000000003057"), name="Acme")
_ADMIN_ID = "00000000-0000-4000-8000-000000013057"
_INVENTORY = {"8f3bda94": {"name": "Windows sample", "asset_count": 3}}


async def _counts(_db, _organization_id, group_ids):
    return {g: _INVENTORY[g] for g in group_ids if g in _INVENTORY}


def test_the_field_is_settable_on_the_primary_profile_only_and_keeps_its_provenance():
    assert "validation_sample_groups" in proposals._contract_paths("primary")
    assert "validation_sample_groups" not in proposals._contract_paths("tracked")
    assert "validation_sample_groups" in org_context.PROVENANCE_EXTRA_PATHS


def test_a_sample_group_change_is_validated_by_the_profile_model():
    kept = proposals.validate_field_changes(
        PRIMARY,
        {},
        [{"field": "validation_sample_groups", "value": [{"platform": "Windows", "asset_group_id": "8f3bda94"}]}],
    )
    assert kept[0]["value"] == [{"platform": "Windows", "asset_group_id": "8f3bda94", "name": ""}]
    with pytest.raises(proposals.ProposalError, match="validation_sample_groups"):
        proposals.validate_field_changes(
            PRIMARY,
            {},
            [{"field": "validation_sample_groups", "value": [{"platform": "Solaris", "asset_group_id": "x"}]}],
        )


@pytest.mark.asyncio
async def test_a_group_the_inventory_does_not_hold_is_refused(monkeypatch):
    monkeypatch.setattr(scopes, "sample_group_counts", _counts)
    kept = [
        {"field": "validation_sample_groups", "value": [{"platform": "Linux", "asset_group_id": "nope", "name": ""}]}
    ]
    with pytest.raises(proposals.ProposalError, match="'nope' \\(Linux\\) is not in this organization's inventory"):
        await proposals.check_sample_groups(object(), PRIMARY.id, kept)


@pytest.mark.asyncio
async def test_a_held_group_takes_the_inventory_name_and_other_fields_are_left_alone(monkeypatch):
    monkeypatch.setattr(scopes, "sample_group_counts", _counts)
    kept = [
        {"field": "regions", "value": ["FR"]},
        {
            "field": "validation_sample_groups",
            "value": [{"platform": "Windows", "asset_group_id": "8f3bda94", "name": ""}],
        },
    ]
    await proposals.check_sample_groups(object(), PRIMARY.id, kept)
    assert kept[0] == {"field": "regions", "value": ["FR"]}
    assert kept[1]["value"] == [{"platform": "Windows", "asset_group_id": "8f3bda94", "name": "Windows sample"}]


class _Db:
    async def flush(self):
        return None


@pytest.mark.asyncio
async def test_apply_changes_saves_the_groups_and_reads_them_back(monkeypatch):
    stored: dict = {"profile": {"name": "Acme"}, "version": 6}

    async def _resolve(_db, _ref):
        return PRIMARY

    async def _current(_db, _organization_id=None):
        return SimpleNamespace(profile=stored["profile"], version=stored["version"])

    async def _save(_db, profile, **kwargs):
        stored["profile"] = profile.model_dump(mode="json")
        stored["version"] += 1
        stored["sources"] = kwargs.get("sources")
        return SimpleNamespace(version=stored["version"])

    monkeypatch.setattr(orgs, "resolve", _resolve)
    monkeypatch.setattr(org_context, "current_version", _current)
    monkeypatch.setattr(org_context, "save_version", _save)
    monkeypatch.setattr(scopes, "sample_group_counts", _counts)
    outcome = await proposals.apply_changes(
        _Db(),
        author_user_id=uuid.UUID(_ADMIN_ID),
        changes=[
            {
                "field": "validation_sample_groups",
                "value": [{"platform": "Windows", "asset_group_id": "8f3bda94"}],
                "basis": "the person chose it",
            }
        ],
        agent_name="CTEM Orchestrator",
        based_on_version=6,
    )
    assert outcome["version"] == 7
    assert outcome["fields"] == ["validation_sample_groups"]
    assert outcome["validation_sample_groups"] == [
        {"platform": "Windows", "asset_group_id": "8f3bda94", "name": "Windows sample", "asset_count": 3}
    ]
    assert stored["sources"]["validation_sample_groups"]["source"] == "agent:CTEM Orchestrator"


@pytest.mark.asyncio
async def test_apply_changes_refuses_before_any_save_when_the_group_is_unknown(monkeypatch):
    async def _resolve(_db, _ref):
        return PRIMARY

    async def _current(_db, _organization_id=None):
        return SimpleNamespace(profile={"name": "Acme"}, version=1)

    async def _save(*_args, **_kwargs):  # pragma: no cover - the refusal comes first
        raise AssertionError("saved a group the inventory does not hold")

    monkeypatch.setattr(orgs, "resolve", _resolve)
    monkeypatch.setattr(org_context, "current_version", _current)
    monkeypatch.setattr(org_context, "save_version", _save)
    monkeypatch.setattr(scopes, "sample_group_counts", _counts)
    with pytest.raises(proposals.ProposalError, match="not in this organization's inventory"):
        await proposals.apply_changes(
            _Db(),
            author_user_id=uuid.UUID(_ADMIN_ID),
            changes=[{"field": "validation_sample_groups", "value": [{"platform": "MacOS", "asset_group_id": "gone"}]}],
        )


@pytest.mark.asyncio
async def test_the_tool_result_reads_the_saved_groups_back(monkeypatch):
    from app.core import database
    from app.services import audit

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, _model, _id):
            return SimpleNamespace(id=_id, is_admin=True)

        async def commit(self):
            return None

    async def _apply(_db, **_kwargs):
        return {
            "organization_id": str(PRIMARY.id),
            "organization": "Acme",
            "version": 7,
            "fields": ["validation_sample_groups"],
            "validation_sample_groups": [
                {"platform": "Windows", "asset_group_id": "8f3bda94", "name": "Windows sample", "asset_count": 3}
            ],
        }

    async def _log_audit(_db, **_kwargs):
        return None

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(proposals, "apply_changes", _apply)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    _, executor = build_organization_context_write_tools(user_id=_ADMIN_ID, caller_is_admin=True)
    answer = await executor.handler(ORGANIZATION_UPDATE_TOOL)(
        changes=[
            {"field": "validation_sample_groups", "value": [{"platform": "Windows", "asset_group_id": "8f3bda94"}]}
        ]
    )
    assert answer.startswith("Saved version 7 of the profile of Acme: validation_sample_groups.")
    assert (
        "Validation sample groups now: Windows: Windows sample (group id 8f3bda94, 3 assets in the inventory)."
        in answer
    )
