# SPDX-License-Identifier: Apache-2.0

"""#6596 on PostgreSQL: the case page, the list view, the title and the owner line give one device count.

The inventory, the signals and the reads are the real ones: the case is read through the API, routed and
re-titled by the sweep, and folded with the members of another case as the list view folds it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import Response
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource
from app.models.organization_asset_owner import OrganizationAssetOwner
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.organization_profile import OrganizationProfileRecord
from app.models.user import User
from app.services import exposure_findings as ef
from app.services.ctem.assets import identifier_index
from app.services.ctem.cases import case_owner as owner_of
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import view_generation
from app.services.ctem.reporting import cases_view as ctem_cases_view
from app.services.ctem.reporting import cases_view as ctem_ctem_cases_view
from app.services.inventory import asset_store
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_cases_view_cache import FakeRedis

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 24, 6, 0, tzinfo=UTC)
CVE = "CVE-2026-1001"


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A Redis of the test's own, no background build, and no index held from another test."""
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


def _case(org: uuid.UUID, owner: uuid.UUID, title: str) -> CtemCase:
    return CtemCase(
        organization_id=org,
        vertical="cyber",
        title=title,
        remediation_kind="patch",
        keys=[f"cve:{CVE}"],
        pinned_issues=[],
        state="analyzing",
        state_since=NOW,
        owner_user_id=owner,
        owner_routed="v8",
        fixed_versions={},
        validations=[],
    )


async def _join(
    session: Any, case: CtemCase, host: str, *, is_open: bool = True, external_id: str | None = None
) -> None:
    signal = CtemSignal(
        id=uuid.uuid4(),
        organization_id=case.organization_id,
        case_id=case.id,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="defender",
        source_external_id=external_id,
        subject_kind="asset",
        subject_ref=host,
        dedupe_key=f"signal-{uuid.uuid4().hex[:8]}",
        evidence={"cve_id": CVE},
        state="case_opened",
        decision={"outcome": "case"},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=NOW,
        last_seen_at=NOW,
        observed_at=NOW,
        seen_count=1,
    )
    session.add(signal)
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=is_open))


async def _inventory(session: Any, org: uuid.UUID, owner: uuid.UUID, hosts: dict[str, tuple[str, str]]) -> None:
    """*hosts*: a canonical key to the asset's name and the hostname its one source record holds."""
    for key, (name, hostname) in hosts.items():
        asset = OrganizationAsset(
            id=uuid.uuid4(), organization_id=org, canonical_key=key, name=name, name_key=name.casefold(), fields={}
        )
        session.add(asset)
        await session.flush()
        session.add_all(
            [
                OrganizationAssetSource(
                    organization_id=org,
                    asset_id=asset.id,
                    source="intune",
                    external_id=f"intune-{key}",
                    identifiers={"hostname": [hostname]},
                ),
                OrganizationAssetRecord(
                    organization_id=org,
                    source="intune",
                    external_id=f"intune-{key}",
                    asset_id=asset.id,
                    name=name,
                    name_key=name.casefold(),
                ),
                OrganizationAssetOwner(
                    organization_id=org, subject_kind="asset", subject_key=key, owner_user_id=owner, origin="person"
                ),
            ]
        )


@pytest.mark.parametrize(
    ("hosts", "names", "expected"),
    [
        # Two laptops whose names match the same two records: neither name says which record is its own.
        ({"a": ("Shared Laptop", "l-1"), "b": ("Shared Laptop", "l-2")}, ["Shared-Laptop", "Shared Laptop"], 2),
        # An ambiguous name beside both of its candidates never bridges them.
        ({"a": ("host-x", "host"), "b": ("host-y", "host")}, ["host", "host-x", "host-y"], 3),
        # Its case names one candidate, in another signal: one device. The other case's host-y settles nothing.
        ({"a": ("host-x", "host"), "b": ("host-y", "host")}, ["host", "host-x"], 1),
    ],
    ids=["shared", "bridge", "split-signals"],
)
async def test_every_surface_gives_one_count(
    hosts: dict[str, tuple[str, str]], names: list[str], expected: int
) -> None:
    async with scratch_database("ctemhostjoin6596", tables=ALL_TABLES, extensions=("vector",)) as db:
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
            await _inventory(session, org.id, admin.id, hosts)
            case, other = (_case(org.id, admin.id, f"Patch {CVE} on 9 devices") for _ in range(2))
            session.add_all([case, other])
            await session.flush()
            for name in names:
                await _join(session, case, name)
            await _join(session, other, "host-y")
            route = owner_of.Route(admin.id, "asset owner (9 of 9 affected assets)")
            session.add(owner_of.owner_event(case.id, route, now=datetime(2026, 12, 1, tzinfo=UTC), actor="system"))
            await session.commit()
            case_id, admin_id = case.id, admin.id
        async with db.sessions() as session:
            await owner_of.route_open_cases(session, now=NOW)
            await session.commit()
        async with db.sessions() as session:
            swept = await session.get(CtemCase, case_id)
            assert swept is not None and swept.owner_routed == "v11"
            # #6683: one device is named as the case page lists it.
            where = "host-x" if expected == 1 else f"{expected} devices"
            assert swept.title == f"Patch {CVE} on {where}"
            event = await owner_of.newest_owner_event(session, case_id)
            assert event.reason == f"asset owner ({expected} of {expected} devices of the case)"
            basis = json.loads(event.evidence)["basis"]
            assert basis["unreconciled"] and basis["unreconciled_note"] == owner_of.UNRECONCILED_NOTE
            events = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "owner")
            assert len((await session.execute(events)).scalars().all()) == 2
            user = await session.get(User, admin_id)
            page: dict[str, Any] = await api.get_ctem_case(case_id, Response(), session, user)
            assert page["asset_count"] == page["asset_table"]["total"] == expected
            view = await ctem_ctem_cases_view.read_view(session, str(admin_id), "cyber")
            members = (
                await session.execute(select(CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case_id))
            ).scalars()
            listed = [view.issues[f"signal:{m}"] for m in members]
            assert rules.aggregates(listed)["asset_count"] == expected
            assert {a for i in listed for a in i.assets} == {a["name"] for a in page["asset_table"]["rows"]}


async def test_closed_members_count_and_rows_no_member_names_are_counted_apart() -> None:
    """An open case with a member closed at source, a joined device and a finding on a record no member names."""
    chrome = {"ws-1": "120.0", "ws-2": "120.0", "ws-closed": "121.0", "ws-joined": "120.0", "ws-finding": "121.0"}
    hosts = [
        {
            "name": name,
            "category": "host",
            "source": "intune",
            "external_id": f"intune-{name}",
            "last_seen": NOW.isoformat(),
            "software": [{"vendor": "Google", "product": "Chrome", "version": version}],
        }
        for name, version in chrome.items()
    ]
    async with scratch_database("ctemhostscope6596", tables=ALL_TABLES, extensions=("vector",)) as db:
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
            session.add(
                OrganizationProfileRecord(
                    organization_id=org.id, revision=1, profile={"assets_exposure": hosts}, source="api"
                )
            )
            await session.flush()
            assert await asset_store.ensure_built(session) == org.id
            keys = (await session.execute(select(OrganizationAsset.canonical_key))).scalars().all()
            session.add_all(
                OrganizationAssetOwner(
                    organization_id=org.id, subject_kind="asset", subject_key=k, owner_user_id=admin.id, origin="person"
                )
                for k in keys
            )
            finding = ef.FindingRow(
                asset_key="ws-finding",
                finding_key=f"{CVE}:chrome",
                kind="vulnerability",
                external_id="finding-1",
                severity="high",
                installed_version="120.0",
                software_vendor="Google",
                software_product="Chrome",
                title=f"{CVE} in Google Chrome",
                identity_keys=("ws-finding",),
            )
            done = await ef.record(
                session,
                organization_id=org.id,
                provider="defender",
                source_kind="sync",
                integration_id="defender-1",
                rows={"ws-finding": [finding]},
                now=NOW,
            )
            assert done.errors == 0
            case = _case(org.id, admin.id, f"Patch {CVE} on 9 devices")
            case.fixed_versions = {"Google Chrome": "121.0"}
            session.add(case)
            await session.flush()
            await _join(session, case, "ws-1")
            await _join(session, case, "ws-2")
            await _join(session, case, "ws-closed", is_open=False, external_id="finding-1")
            route = owner_of.Route(admin.id, "asset owner (9 of 9 affected assets)")
            session.add(owner_of.owner_event(case.id, route, now=datetime(2026, 12, 1, tzinfo=UTC), actor="system"))
            await session.commit()
            case_id, admin_id = case.id, admin.id
        async with db.sessions() as session:
            await owner_of.route_open_cases(session, now=NOW)
            await session.commit()
        async with db.sessions() as session:
            user = await session.get(User, admin_id)
            page: dict[str, Any] = await api.get_ctem_case(case_id, Response(), session, user)
    table = page["asset_table"]
    # One scope: every device the members name, the one closed at source included.
    assert page["title"] == f"Patch {CVE} on 3 devices"
    assert page["owner_basis"]["affected"] == 3
    # #6724: the table's total is that count too, whatever it lists beside the case.
    assert page["asset_count"] == table["total"] == table["member_count"] == 3
    assert page["open_asset_count"] == 2
    # The table lists two more devices beside it, and says why.
    assert (table["joined_count"], table["finding_only_count"], table["added"]["total"]) == (1, 1, 2)
    assert {r["name"] for r in table["rows"] if not r["on_case"]} == {"ws-joined", "ws-finding"}
    # The title, the tile and the table count the case, and the closing line names both groups.
    assert (
        "The close also waits for 2 devices not on this case: 1 the inventory reads below the fix, "
        in (table["closing"]["text"])
    )
    assert table["count_note"] == (
        "3 named by the issues of the case (its device count), plus 1 the inventory runs below the fix, "
        "1 only a source's finding names, on an inventory record no issue of the case names"
    )
    rows = {r["name"]: r for r in table["rows"]}
    assert rows["ws-joined"]["joined"] is True and rows["ws-finding"]["added_by"] == "finding"
    assert {n for n, r in rows.items() if not r["joined"] and r["added_by"] is None} == {"ws-1", "ws-2", "ws-closed"}
