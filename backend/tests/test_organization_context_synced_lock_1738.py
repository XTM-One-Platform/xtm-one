"""A profile save is judged against what the client was given, not the stale version JSON (#1738).

Since #1543 ``GET /organization-context`` answers the asset rows from the
records, where a sync writes its fresh ``last_seen``. The #1367 lock compared
the submitted rows with the stored version JSON, so saving an owned domain was
refused on a synced row the admin never touched. ``PATCH`` saves top-level
fields alone, no asset row travels.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.v1 import organization_profile as api
from app.services.organization import profile as oc

_ORG = uuid.uuid4()
_SYNCED = {"name": "Laptop-1", "source": "intune", "external_id": "dev-1", "last_seen": "2026-11-20T00:00:00Z"}


class _Db:
    def __init__(self) -> None:
        self.committed = False

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        return None

    async def refresh(self, _row: Any) -> None:
        return None


def _store(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any], records: list[dict[str, Any]], *, imported: bool = False
) -> list[Any]:
    """Version 1 holds *stored*; the records hold *records* (what a sync wrote since).

    *imported*: the records own the rows (#1543), so a profile save ignores them (#1752).
    """
    saved: list[Any] = []
    row = SimpleNamespace(
        revision=1,
        version=1,
        profile=stored,
        organization_id=_ORG,
        source="form",
        sources=None,
        created_at=None,
        updated_at=None,
        author_user_id=None,
    )

    async def current_version(_db: Any, _org: Any = None) -> Any:
        return saved[-1] if saved else row

    async def hydrated_profile(_db: Any, version_row: Any) -> oc.OrganizationProfile:
        profile = oc.parse_profile(version_row.profile)
        return profile.model_copy(update={"assets_exposure": [oc.AssetEntry.model_validate(r) for r in records]})

    async def save_version(_db: Any, profile: Any, **kwargs: Any) -> Any:
        oc.check_revision(kwargs.get("expected_revision"), saved[-1] if saved else row)
        new = SimpleNamespace(
            revision=len(saved) + 2,
            version=len(saved) + 2,
            profile=profile.model_dump(mode="json"),
            organization_id=_ORG,
            source=kwargs.get("source"),
            sources=kwargs.get("sources"),
            created_at=None,
            updated_at=None,
            author_user_id=None,
        )
        saved.append(new)
        return new

    async def no_problem(_db: Any, _profile: Any) -> None:
        return None

    async def named(_db: Any, *, user_id: Any, profile: Any) -> Any:
        return profile

    async def is_imported(_db: Any, _org: Any) -> bool:
        return imported

    monkeypatch.setattr("app.services.inventory.asset_records.is_imported", is_imported)
    monkeypatch.setattr(oc, "current_version", current_version)
    monkeypatch.setattr(oc, "hydrated_profile", hydrated_profile)
    monkeypatch.setattr(oc, "save_version", save_version)
    monkeypatch.setattr("app.services.ctem.ticketing.ticketing.target_problem", no_problem)
    monkeypatch.setattr("app.services.organization.opencti_pirs.name_saved_pirs", named)
    return saved


def _get_body(records: list[dict[str, Any]], stored: dict[str, Any]) -> dict[str, Any]:
    """What ``GET`` answered: the stored version with the asset rows of the records."""
    profile = oc.parse_profile(stored).model_copy(
        update={"assets_exposure": [oc.AssetEntry.model_validate(r) for r in records]}
    )
    return profile.model_dump(mode="json")


@pytest.mark.asyncio
async def test_a_put_of_the_get_body_passes_after_a_sync_moved_last_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = {"assets_exposure": [_SYNCED], "owned_domains": []}
    records = [{**_SYNCED, "last_seen": "2026-11-24T06:00:00Z"}]
    saved = _store(monkeypatch, stored, records)
    body = _get_body(records, stored)
    body["owned_domains"] = ["example.com"]
    db: Any = _Db()
    await api.save_organization_context(
        api.SaveOrganizationContextRequest(profile=body, revision=1),
        db=db,
        admin=SimpleNamespace(id=uuid.uuid4()),
    )
    assert db.committed and saved[-1].profile["owned_domains"] == ["example.com"]


@pytest.mark.asyncio
async def test_a_hand_edit_of_a_synced_field_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = {"assets_exposure": [_SYNCED]}
    records = [{**_SYNCED, "last_seen": "2026-11-24T06:00:00Z"}]
    saved = _store(monkeypatch, stored, records)
    body = _get_body(records, stored)
    body["assets_exposure"][0]["name"] = "Renamed by hand"
    db: Any = _Db()
    with pytest.raises(HTTPException) as exc:
        await api.save_organization_context(
            api.SaveOrganizationContextRequest(profile=body, revision=1),
            db=db,
            admin=SimpleNamespace(id=uuid.uuid4()),
        )
    assert exc.value.status_code == 422 and "kept in sync from intune" in exc.value.detail
    assert saved == [] and not db.committed


@pytest.mark.asyncio
async def test_a_patch_saves_its_fields_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = {"assets_exposure": [_SYNCED], "owned_domains": ["a.example"]}
    records = [{**_SYNCED, "last_seen": "2026-11-24T06:00:00Z"}]
    saved = _store(monkeypatch, stored, records)
    db: Any = _Db()
    await api.patch_organization_context(
        api.PatchOrganizationContextRequest(fields={"owned_domains": ["a.example", "b.example"]}, revision=1),
        db=db,
        admin=SimpleNamespace(id=uuid.uuid4()),
    )
    assert db.committed
    assert saved[-1].profile["owned_domains"] == ["a.example", "b.example"]
    # The asset list is the stored one, untouched: no row write follows from the patch.
    assert saved[-1].profile["assets_exposure"][0]["last_seen"] == _SYNCED["last_seen"]


@pytest.mark.asyncio
async def test_a_put_ignores_the_rows_once_the_records_own_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1752: the rows a PUT carries are ignored and named, the stored lists kept: no lock, no row write."""
    stored = {"assets_exposure": [_SYNCED], "owned_domains": []}
    records = [{**_SYNCED, "last_seen": "2026-11-24T06:00:00Z"}]
    saved = _store(monkeypatch, stored, records, imported=True)
    body = _get_body(records, stored)
    body["assets_exposure"][0]["name"] = "Renamed by hand"
    body["asset_groups"] = [{"name": "dmz"}]
    body["owned_domains"] = ["example.com"]
    db: Any = _Db()
    answer = await api.save_organization_context(
        api.SaveOrganizationContextRequest(profile=body, revision=1),
        db=db,
        admin=SimpleNamespace(id=uuid.uuid4()),
    )
    assert db.committed and "ignored_row_fields" not in answer.model_dump(mode="json")
    assert saved[-1].profile["owned_domains"] == ["example.com"]
    # The stored lists go back untouched, so save_version finds no list change to apply to the records.
    assert saved[-1].profile["assets_exposure"] == oc.parse_profile(stored).model_dump(mode="json")["assets_exposure"]
    assert saved[-1].profile["asset_groups"] == []


@pytest.mark.asyncio
async def test_a_put_without_rows_saves_while_a_sync_rewrites_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1752: a client that sends no row list saves whatever a sync did to the records since its GET."""
    stored = {"assets_exposure": [_SYNCED], "owned_domains": []}
    records = [{**_SYNCED, "name": "Laptop-1 renamed by Intune", "last_seen": "2026-11-24T06:00:00Z"}]
    saved = _store(monkeypatch, stored, records, imported=True)
    db: Any = _Db()
    answer = await api.save_organization_context(
        api.SaveOrganizationContextRequest(profile={"owned_domains": ["example.com"]}, revision=1),
        db=db,
        admin=SimpleNamespace(id=uuid.uuid4()),
    )
    assert db.committed
    assert saved[-1].profile["owned_domains"] == ["example.com"]
    # #1752 slice 3b: the answer carries no row list; #5251 S4a: and no row count.
    assert "assets_exposure" not in answer.profile and "asset_groups" not in answer.profile
    assert "row_counts" not in answer.model_dump(mode="json")


@pytest.mark.asyncio
async def test_a_put_without_rows_keeps_the_stored_lists_before_the_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1752 slice 3b: GET answers no row list, so a PUT that leaves them out never clears them."""
    stored = {"assets_exposure": [_SYNCED], "asset_groups": [{"name": "dmz"}], "owned_domains": []}
    saved = _store(monkeypatch, stored, [_SYNCED])
    db: Any = _Db()
    answer = await api.save_organization_context(
        api.SaveOrganizationContextRequest(profile={"owned_domains": ["example.com"]}, revision=1),
        db=db,
        admin=SimpleNamespace(id=uuid.uuid4()),
    )
    assert db.committed and saved[-1].profile["owned_domains"] == ["example.com"]
    assert [a["name"] for a in saved[-1].profile["assets_exposure"]] == ["Laptop-1"]
    assert [g["name"] for g in saved[-1].profile["asset_groups"]] == ["dmz"]
    assert "assets_exposure" not in answer.profile


@pytest.mark.asyncio
async def test_a_patch_judges_links_on_the_records_once_they_own_the_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """#5251: the stored JSON carries no asset row once imported; a primary asset's link is judged on the records."""
    stored = {"primary_assets": [{"name": "Payments", "asset_names": ["Laptop-1"]}], "owned_domains": []}
    saved = _store(monkeypatch, stored, [_SYNCED], imported=True)
    db: Any = _Db()
    admin: Any = SimpleNamespace(id=uuid.uuid4())
    await api.patch_organization_context(
        api.PatchOrganizationContextRequest(fields={"owned_domains": ["example.com"]}, revision=1),
        db=db,
        admin=admin,
    )
    assert db.committed and saved[-1].profile["owned_domains"] == ["example.com"]


@pytest.mark.asyncio
async def test_a_domain_settings_save_judges_links_on_the_records(monkeypatch: pytest.MonkeyPatch) -> None:
    """#5251: PUT /signals/settings never answers 422 on a link the records hold and the stored JSON does not."""
    from app.api.v1 import domain_settings as domain_api

    stored = {"primary_assets": [{"name": "Payments", "asset_names": ["Laptop-1"]}], "owned_domains": []}
    saved = _store(monkeypatch, stored, [_SYNCED], imported=True)

    async def no_primary(_db: Any) -> None:
        return None

    monkeypatch.setattr(domain_api, "get_primary_organization", no_primary)
    db: Any = _Db()
    admin: Any = SimpleNamespace(id=uuid.uuid4())
    await domain_api._save(
        db,
        admin,
        "signals",
        domain_api.SaveDomainSettingsRequest(settings={"owned_domains": ["example.com"]}),
    )
    assert db.committed and saved[-1].profile["owned_domains"] == ["example.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["assets_exposure", "asset_groups", "not_a_field"])
async def test_a_patch_refuses_rows_and_unknown_fields(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    saved = _store(monkeypatch, {}, [])
    db: Any = _Db()
    with pytest.raises(HTTPException) as exc:
        await api.patch_organization_context(
            api.PatchOrganizationContextRequest(fields={field: []}),
            db=db,
            admin=SimpleNamespace(id=uuid.uuid4()),
        )
    assert exc.value.status_code == 422 and saved == []


@pytest.mark.asyncio
async def test_a_stale_patch_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    saved = _store(monkeypatch, {}, [])
    with pytest.raises(HTTPException) as exc:
        await api.patch_organization_context(
            api.PatchOrganizationContextRequest(fields={"owned_domains": ["x.example"]}, revision=7),
            db=_Db(),
            admin=SimpleNamespace(id=uuid.uuid4()),
        )
    assert exc.value.status_code == 409 and saved == []
