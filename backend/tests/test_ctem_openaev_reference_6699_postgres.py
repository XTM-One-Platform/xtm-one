# SPDX-License-Identifier: Apache-2.0

"""#6699 on PostgreSQL: a case stored before the change shows one row for its OpenAEV asset, on every read."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import Response

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource
from app.models.organization_asset_owner import OrganizationAssetOwner
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.user import User
from app.services import exposure_findings as ef
from app.services.ctem.assets import case_assets as ctem_case_assets
from app.services.ctem.assets import identifier_index
from app.services.ctem.assets.case_devices import case_devices
from app.services.ctem.cases import case_owner as owner_of
from app.services.ctem.cases import view_generation
from app.services.ctem.reporting import cases_view as ctem_cases_view
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_cases_view_cache import FakeRedis

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
HOST = "host-1.example.com"


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    redis = FakeRedis()

    async def own_redis() -> Any:
        return redis

    monkeypatch.setattr(view_generation, "redis", own_redis)
    monkeypatch.setattr(ctem_cases_view, "_revalidate", lambda *_a, **_k: None)
    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    identifier_index._identifier_memo.clear()
    yield
    identifier_index._identifier_memo.clear()


@pytest.mark.parametrize("matched", [True, False], ids=["matched", "unmatched"])
async def test_the_case_of_one_openaev_asset_has_one_row_everywhere(matched: bool) -> None:
    async with scratch_database("ctemreference6699", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
            admin = User(
                id=uuid.uuid4(),
                email=f"admin-{uuid.uuid4().hex[:8]}@test.local",
                full_name="Admin",
                hashed_password="x",
                role="admin",
            )
            session.add_all([org, admin])
            await session.flush()
            if matched:
                asset = OrganizationAsset(
                    id=uuid.uuid4(), organization_id=org.id, canonical_key="a", name=HOST, name_key=HOST, fields={}
                )
                session.add(asset)
                await session.flush()
                session.add_all(
                    [
                        OrganizationAssetSource(
                            organization_id=org.id,
                            asset_id=asset.id,
                            source="intune",
                            external_id="intune-a",
                            identifiers={"hostname": [HOST]},
                        ),
                        OrganizationAssetRecord(
                            organization_id=org.id,
                            source="intune",
                            external_id="intune-a",
                            asset_id=asset.id,
                            name=HOST,
                            name_key=HOST,
                        ),
                        OrganizationAssetOwner(
                            organization_id=org.id,
                            subject_kind="asset",
                            subject_key="a",
                            owner_user_id=admin.id,
                            origin="person",
                        ),
                    ]
                )
            asset_id = str(uuid.uuid4())
            check = {
                "provider": "openaev",
                "kind": "rescan",
                "result": "not_exposed",
                "conclusive": True,
                # The scan ran after the delivery that wrote the finding.
                "at": (NOW + timedelta(hours=1)).isoformat(),
                "scope": "case_assets",
                "asset_count": 1,
            }
            # As stored before the change: the key and the routing mark of the earlier version.
            case, closed = (
                CtemCase(
                    organization_id=org.id,
                    vertical="cyber",
                    title="Close an exposure",
                    remediation_kind="close_exposure",
                    keys=[f"close_exposure:asset/openaev asset {asset_id}"],
                    pinned_issues=[],
                    state=state,
                    state_since=NOW,
                    owner_user_id=admin.id,
                    owner_routed="v9",
                    fixed_versions={},
                    validations=validations,
                )
                for state, validations in (("analyzing", []), ("resolved", [check]))
            )
            session.add_all([case, closed])
            await session.flush()
            before = owner_of.Route(admin.id, "asset owner (1 of 2 affected assets)")
            session.add(owner_of.owner_event(case.id, before, now=NOW - timedelta(days=1), actor="system"))
            for held in (case, closed):
                signal = CtemSignal(
                    id=uuid.uuid4(),
                    organization_id=org.id,
                    case_id=held.id,
                    trigger_path="surface_drift",
                    lens="outside",
                    source_provider="openaev",
                    source_external_id=asset_id,
                    subject_kind="asset",
                    subject_ref=f"openaev asset {asset_id}",
                    dedupe_key=f"surface_drift:{uuid.uuid4().hex}",
                    evidence={"event": "asset_created", "assets": ["Server One"], "hostnames": [HOST]},
                    state="case_opened",
                    decision={
                        "outcome": "case",
                        "reconcile": {
                            "assets": [HOST] if matched else [],
                            "unmatched_assets": ["Server One"] if matched else ["Server One", HOST],
                        },
                    },
                    recorded_via="listener",
                    recorded_by="system",
                    first_seen_at=NOW,
                    last_seen_at=NOW,
                    observed_at=NOW,
                    seen_count=1,
                )
                session.add(signal)
                session.add(
                    CtemCaseIssue(
                        case_id=held.id, source="signal", external_id=str(signal.id), open=held.state != "resolved"
                    )
                )
            # The finding the same delivery wrote, under the asset's name.
            finding = ef.FindingRow(
                asset_key="Server One",
                finding_key=f"source:{asset_id}",
                kind="exposure",
                external_id=asset_id,
                title="New internet-facing host",
                identity_keys=("Server One",),
            )
            done = await ef.record(
                session,
                organization_id=org.id,
                provider="openaev",
                source_kind="listener",
                integration_id="aev-1",
                rows={"Server One": [finding]},
                close_gone=False,
                now=NOW,
            )
            assert done.errors == 0
            await session.commit()
            case_id, closed_id, admin_id, org_id = case.id, closed.id, admin.id, org.id
        async with db.sessions() as session:
            await owner_of.route_open_cases(session, now=NOW)
            await session.commit()
        async with db.sessions() as session:
            user = await session.get(User, admin_id)
            page: dict[str, Any] = await api.get_ctem_case(case_id, Response(), session, user)
            shut: dict[str, Any] = await api.get_ctem_case(closed_id, Response(), session, user)
            stored = await session.get(CtemCase, case_id)
            devices = await case_devices(session, stored)
            by_case, _verticals = await ctem_case_assets._signal_names_by_case(session, org_id)
            event = await owner_of.newest_owner_event(session, case_id)
    for read in (page, shut):
        rows = read["asset_table"]["rows"]
        assert [(r["name"], r["in_inventory"]) for r in rows] == [(HOST, matched)]
        assert read["asset_count"] == read["asset_table"]["total"] == 1
        assert not read["assets_not_in_inventory"]
        assert asset_id not in str([r["name"] for r in rows])
    assert shut["asset_table"]["rows"][0]["state"] == "not_exposed"
    assert "no check proves" not in shut["asset_table"]["closing"]["text"]
    # The page is corrected, the case is not moved: an open case stays open, its key as it was.
    assert page["state"] == "analyzing" and stored is not None
    assert stored.keys == [f"close_exposure:asset/openaev asset {asset_id}"] and stored.owner_routed.startswith("v11")
    assert devices.open_count() == 1
    assert by_case == {str(case_id): [HOST]}
    if matched:
        assert event.reason == "asset owner (1 of 1 devices of the case)"
