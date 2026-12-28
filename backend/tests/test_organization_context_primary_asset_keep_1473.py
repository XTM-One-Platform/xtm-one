"""Hand-typed primary assets survive the OpenCRQ reconcile and the primary-asset sync (#1473).

A link set by the reconcile never hands a typed row to the sync; a sync only
removes the rows it wrote; a primary asset whose criticality the reconcile pushes
below the sync's threshold stays in the profile; a stale save is refused and
a save says which rows it dropped. The version history and its restore were removed with #5187.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.v1 import organization_profile as api
from app.integrations.providers.opencrq import primary_assets
from app.services.inventory import platform_import as imp
from app.services.inventory.opencrq_primary_assets import plan_sync
from app.services.organization import profile as oc

_SYNC = "sync-1"


def _typed(name: str, criticality: str) -> dict[str, Any]:
    return {"name": name, "criticality": criticality, "owner": f"{name} owner", "business_service": f"{name} svc"}


def _assets(levels: dict[str, str]) -> list[dict[str, Any]]:
    # OpenCRQ primary assets rated by one security need (#1591): the highest need is the criticality.
    return [{"id": f"a-{name}", "name": name, "availability": level} for name, level in levels.items()]


def _sync_read(assets: list[dict[str, Any]], min_level: str = "high") -> imp.ReadResult:
    rows = [j for j in (primary_assets.opencrq_primary_asset(a, min_level) for a in assets) if j]
    return imp.ReadResult(rows=rows, total=len(rows))


def test_a_saved_opencrq_key_keeps_a_typed_row_typed() -> None:
    profile = oc.parse_profile(
        {"primary_assets": [{**_typed("ERP", "medium"), "source": "manual", "opencrq_asset_id": "a-1"}]}
    )
    pa_row = profile.primary_assets[0]
    assert (pa_row.source, pa_row.external_id) == ("manual", "")
    assert "opencrq_asset_id" not in pa_row.model_dump()


def test_a_row_saved_before_provenance_still_reads_as_an_opencrq_row() -> None:
    pa_row = oc.parse_profile({"primary_assets": [{"name": "Payments", "opencrq_asset_id": "a-1"}]}).primary_assets[0]
    assert (pa_row.source, pa_row.external_id) == ("opencrq", "a-1")


def test_three_typed_primary_assets_survive_the_reconcile_then_the_sync() -> None:
    """The acceptance scenario: critical, medium and low typed, OpenCRQ assets of the same names."""
    profile = oc.parse_profile(
        {"primary_assets": [_typed("Core", "critical"), _typed("Billing", "medium"), _typed("Wiki", "low")]}
    )
    assets = _assets({"Core": "high", "Billing": "high", "Wiki": "high"})
    reconcile = plan_sync(profile, assets)
    # #5263: a same-name row IS the OpenCRQ primary asset: nothing linked, nothing pulled.
    assert reconcile.linked == [] and reconcile.pulled == []
    # Saved then read back, as the next request does.
    saved = oc.parse_profile(reconcile.profile.model_dump(mode="json"))
    assert {j.source for j in saved.primary_assets} == {"manual"}
    # #1591: nothing is pushed to OpenCRQ; the sync reads the same primary assets (>= high).
    assert reconcile.pushed == []
    plan = imp.plan_import(saved, "primary_assets", "opencrq", _sync_read(assets), remove_gone=True, sync_id=_SYNC)
    assert plan.profile is not None
    pa_rows = {j.name: j for j in plan.profile.primary_assets}
    assert sorted(pa_rows) == ["Billing", "Core", "Wiki"]
    for name in ("Core", "Billing", "Wiki"):
        assert (pa_rows[name].owner, pa_rows[name].business_service) == (f"{name} owner", f"{name} svc")
        assert pa_rows[name].source == "manual"


def test_a_row_already_converted_by_an_older_build_is_kept_by_the_sync() -> None:
    """Rows stored as opencrq with no sync stamp (written by a link before #1473) are reported, never removed."""
    stored = oc.PrimaryAsset(
        name="Billing", criticality="medium", source="opencrq", external_id="a-Billing", owner="CFO"
    )
    profile = oc.OrganizationProfile(primary_assets=[stored])
    plan = imp.plan_import(profile, "primary_assets", "opencrq", _sync_read([]), remove_gone=True, sync_id=_SYNC)
    assert plan.gone == ["Billing"] and plan.gone_kept == ["Billing"]
    assert plan.profile is not None and [j.owner for j in plan.profile.primary_assets] == ["CFO"]
    assert plan.as_dict()["gone_kept"] == ["Billing"]


def test_a_sync_still_removes_the_rows_it_wrote() -> None:
    mine = oc.PrimaryAsset(name="Old", source="opencrq", external_id="a-Old", sync_id=_SYNC)
    plan = imp.plan_import(
        oc.OrganizationProfile(primary_assets=[mine]),
        "primary_assets",
        "opencrq",
        _sync_read([]),
        remove_gone=True,
        sync_id=_SYNC,
    )
    assert plan.gone == ["Old"] and plan.gone_kept == []
    assert plan.profile is not None and plan.profile.primary_assets == []


def test_the_reconcile_never_releases_a_synced_row() -> None:
    # #1591: no criticality is pushed, so no synced row falls below the sync's threshold by the reconcile.
    synced = oc.PrimaryAsset(
        name="Billing", criticality="medium", source="opencrq", external_id="a-Billing", sync_id=_SYNC, owner="CFO"
    )
    plan = plan_sync(oc.OrganizationProfile(primary_assets=[synced]), _assets({"Billing": "high"}))
    assert plan.released == [] and plan.pushed == []
    pa_row = plan.profile.primary_assets[0]
    assert (pa_row.source, pa_row.external_id, pa_row.owner) == ("opencrq", "a-Billing", "CFO")
    assert plan.summary()["kept_below_sync_threshold"] == []


def test_removed_rows_names_what_a_save_dropped() -> None:
    before = oc.OrganizationProfile(
        primary_assets=[oc.PrimaryAsset(name="A"), oc.PrimaryAsset(name="B", source="opencrq", external_id="x")],
        software=[oc.SoftwareEntry(product="Splunk")],
    ).model_dump(mode="json")
    after = oc.OrganizationProfile(
        primary_assets=[oc.PrimaryAsset(name="A")], software=[oc.SoftwareEntry(product="Splunk")]
    )
    assert oc.removed_rows(before, after.model_dump(mode="json")) == {"primary_assets": ["B"]}
    assert oc.removed_rows(None, after.model_dump(mode="json")) == {}


class _Db:
    def __init__(self) -> None:
        self.committed = False

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:  # pragma: no cover
        pass

    async def refresh(self, _row: Any) -> None:
        pass


def _row(revision: int, profile: dict[str, Any], sources: dict[str, Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        revision=revision,
        version=revision,
        profile=profile,
        source="api",
        sources=sources,
        created_at=None,
        updated_at=None,
        author_user_id=None,
    )


def _store(monkeypatch: pytest.MonkeyPatch, revisions: dict[int, dict[str, Any]]) -> list[SimpleNamespace]:
    saved: list[SimpleNamespace] = []

    async def current_version(_db: Any, organization_id: Any = None) -> SimpleNamespace:
        latest = max(revisions)
        return _row(latest, revisions[latest])

    async def save_version(_db: Any, profile: Any, **kwargs: Any) -> SimpleNamespace:
        oc.check_revision(kwargs.get("expected_revision"), _row(max(revisions), {}))
        row = _row(max(revisions) + 1, profile.model_dump(mode="json"), kwargs.get("sources"))
        revisions[row.revision] = row.profile
        saved.append(row)
        return row

    monkeypatch.setattr(oc, "current_version", current_version)
    monkeypatch.setattr(oc, "save_version", save_version)
    return saved


@pytest.mark.asyncio
async def test_a_save_based_on_a_stale_revision_is_refused_and_nothing_is_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    """Client A added a primary asset (revision 2); client B saves its copy read at revision 1: 409, A's save kept."""
    revisions: dict[int, dict[str, Any]] = {
        1: {"primary_assets": [{"name": "A"}]},
        2: {"primary_assets": [{"name": "A"}, {"name": "B"}]},
    }
    saved = _store(monkeypatch, revisions)
    body = api.SaveOrganizationContextRequest(profile={"primary_assets": [{"name": "A"}]}, revision=1)
    admin: Any = SimpleNamespace(id=uuid.uuid4())
    db: Any = _Db()
    with pytest.raises(HTTPException) as exc:
        await api.save_organization_context(body, db=db, admin=admin)
    assert exc.value.status_code == 409 and "revision 1" in exc.value.detail
    assert saved == [] and max(revisions) == 2
