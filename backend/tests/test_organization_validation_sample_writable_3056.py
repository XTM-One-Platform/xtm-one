"""Agents write and propose ``validation_sample_groups`` like the settings card (#3056).

The field is a path of the primary profile (not of a tracked organization, not in identity-only
mode); each ``asset_group_id`` must name a synced OpenAEV ``asset_groups`` row, else the write,
the proposal and the accept are refused naming the import that syncs it. No database: the
inventory read is a fake session answering the synced external ids.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services import organization_context as org_context
from app.services import organization_context_proposals as proposals

PRIMARY = SimpleNamespace(role="primary")
TRACKED = SimpleNamespace(role="tracked")
SYNCED = "aev-group-1"
SAMPLE = [{"platform": "Windows", "asset_group_id": SYNCED, "name": "Windows sample"}]


class _Scalars:
    def __init__(self, values: list[str]) -> None:
        self._values = values

    def all(self) -> list[str]:
        return list(self._values)


class _Result:
    def __init__(self, values: list[str]) -> None:
        self._values = values

    def scalars(self) -> _Scalars:
        return _Scalars(self._values)


class _Inventory:
    """A session whose ``asset_groups`` hold the OpenAEV groups *synced*."""

    def __init__(self, synced: set[str]) -> None:
        self.synced = synced
        self.statements: list[object] = []

    async def execute(self, statement):
        self.statements.append(statement)
        wanted = statement.whereclause.clauses[-1].right.value
        return _Result([g for g in wanted if g in self.synced])


def test_the_field_is_a_path_of_the_primary_profile_only():
    assert proposals.VALIDATION_SAMPLE_FIELD in proposals._contract_paths("primary")
    assert proposals.VALIDATION_SAMPLE_FIELD not in proposals._contract_paths("tracked")
    assert proposals.VALIDATION_SAMPLE_FIELD not in {path for path, _label in org_context.CONTRACT_FIELDS}


def test_the_field_is_out_of_identity_only_mode(monkeypatch):
    monkeypatch.setattr(org_context, "identity_only", lambda: True)
    assert proposals.VALIDATION_SAMPLE_FIELD not in proposals._contract_paths("primary")


def test_a_sample_group_change_is_validated_and_normalised():
    kept = proposals.validate_field_changes(PRIMARY, {}, [{"field": "validation_sample_groups", "value": SAMPLE}])
    assert kept[0]["field"] == "validation_sample_groups"
    assert kept[0]["value"] == SAMPLE
    assert kept[0]["conflict"] is False


def test_two_entries_for_one_platform_keep_the_last_one():
    value = [
        {"platform": "Windows", "asset_group_id": "aev-old", "name": "Old"},
        {"platform": "Windows", "asset_group_id": SYNCED, "name": "Windows sample"},
    ]
    kept = proposals.validate_field_changes(PRIMARY, {}, [{"field": "validation_sample_groups", "value": value}])
    assert kept[0]["value"] == SAMPLE


def test_an_unknown_platform_is_refused_with_the_field_named():
    with pytest.raises(proposals.ProposalError, match="validation_sample_groups"):
        proposals.validate_field_changes(
            PRIMARY,
            {},
            [{"field": "validation_sample_groups", "value": [{"platform": "Amiga", "asset_group_id": SYNCED}]}],
        )


async def test_a_synced_group_passes_the_inventory_check():
    db = _Inventory({SYNCED})
    entries = [{"field": "validation_sample_groups", "value": SAMPLE}]
    await proposals.check_sample_groups(db, uuid.uuid4(), entries)  # type: ignore[arg-type]
    assert len(db.statements) == 1


async def test_a_group_absent_from_the_inventory_is_refused_naming_the_import():
    db = _Inventory(set())
    entries = [{"field": "validation_sample_groups", "value": SAMPLE}]
    with pytest.raises(proposals.ProposalError, match="run_organization_import") as refused:
        await proposals.check_sample_groups(db, uuid.uuid4(), entries)  # type: ignore[arg-type]
    assert SYNCED in str(refused.value)
    assert "asset_groups" in str(refused.value)


async def test_other_fields_never_read_the_inventory():
    db = _Inventory(set())
    await proposals.check_sample_groups(db, uuid.uuid4(), [{"field": "sector", "value": "Retail"}])  # type: ignore[arg-type]
    assert db.statements == []


def _patch_target(monkeypatch, *, profile: dict | None = None):
    from app.services import organizations as orgs

    target = SimpleNamespace(id=uuid.uuid4(), role="primary", name="Acme", archived_at=None)

    async def resolve(_db, _name):
        return target

    async def current_version(_db, _organization_id):
        return SimpleNamespace(version=4, profile=profile or {}) if profile is not None else None

    monkeypatch.setattr(orgs, "resolve", resolve)
    monkeypatch.setattr(org_context, "current_version", current_version)
    return target


class _Session(_Inventory):
    def __init__(self, synced: set[str]) -> None:
        super().__init__(synced)
        self.added: list[object] = []

    def add(self, row) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None


async def test_update_saves_a_new_version_with_the_sample_group(monkeypatch):
    _patch_target(monkeypatch, profile={})
    saved: dict = {}

    async def save_version(_db, profile, **kwargs):
        saved["profile"] = profile
        saved.update(kwargs)
        return SimpleNamespace(version=5)

    monkeypatch.setattr(org_context, "save_version", save_version)
    outcome = await proposals.apply_changes(
        _Session({SYNCED}),  # type: ignore[arg-type]
        author_user_id=uuid.uuid4(),
        changes=[{"field": "validation_sample_groups", "value": SAMPLE, "basis": "approved sample"}],
        agent_name="CTEM Assistant",
    )
    assert outcome["version"] == 5
    assert outcome["fields"] == ["validation_sample_groups"]
    assert [g.model_dump() for g in saved["profile"].validation_sample_groups] == SAMPLE


async def test_update_with_an_unsynced_group_saves_nothing(monkeypatch):
    _patch_target(monkeypatch, profile={})

    async def save_version(*_args, **_kwargs):
        raise AssertionError("nothing is saved")

    monkeypatch.setattr(org_context, "save_version", save_version)
    with pytest.raises(proposals.ProposalError, match="run_organization_import"):
        await proposals.apply_changes(
            _Session(set()),  # type: ignore[arg-type]
            author_user_id=uuid.uuid4(),
            changes=[{"field": "validation_sample_groups", "value": SAMPLE}],
        )


async def test_a_proposal_stores_the_sample_group_for_an_administrator(monkeypatch):
    _patch_target(monkeypatch, profile={})
    db = _Session({SYNCED})
    row = await proposals.propose(
        db,  # type: ignore[arg-type]
        author_user_id=uuid.uuid4(),
        changes=[{"field": "validation_sample_groups", "value": SAMPLE, "basis": "approved sample"}],
    )
    assert row.kind == "fields"
    assert [p["field"] for p in row.proposals] == ["validation_sample_groups"]
    assert row.proposals[0]["value"] == SAMPLE
    assert db.added == [row]


async def test_a_proposal_with_an_unsynced_group_is_refused(monkeypatch):
    _patch_target(monkeypatch, profile={})
    db = _Session(set())
    with pytest.raises(proposals.ProposalError, match="run_organization_import"):
        await proposals.propose(
            db,  # type: ignore[arg-type]
            author_user_id=uuid.uuid4(),
            changes=[{"field": "validation_sample_groups", "value": SAMPLE}],
        )
    assert db.added == []
