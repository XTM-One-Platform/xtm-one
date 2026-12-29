# SPDX-License-Identifier: Apache-2.0

"""#6672 on PostgreSQL: what an Aikido finding leaves to a patch close, and the inventory rows its ids read."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import member_close
from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import asset_records as records
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_held_close_6580_postgres import NOW, _case, _signal

pytestmark = pytest.mark.integration

IMAGE = "vendor/image-a"


def _database() -> Any:
    return scratch_database("ctemaikidosubject", tables=ALL_TABLES, extensions=("vector",))


async def _inventory(session: Any, org: uuid.UUID, *rows: dict[str, Any]) -> None:
    session.add(
        OrganizationProfileRecord(organization_id=org, revision=1, profile={"assets_exposure": []}, source="api")
    )
    await session.flush()
    await records.ensure_records(session, org)
    await records.upsert_records(session, org, list(rows), origin="sync:test", actor="sync:test")
    await session.flush()


def _row(name: str, source: str, external_id: str) -> dict[str, Any]:
    return {"name": name, "category": "source_code", "source": source, "external_id": external_id}


def _finding(org: uuid.UUID, issue: str, *, image: bool) -> Any:
    """A signal recorded before #6580: no evidence key names its ids."""
    signal = _signal(org, issue, entry=None)
    left = ["portal", "1234567", *([IMAGE, "7654321"] if image else [])]
    signal.evidence = {
        **signal.evidence,
        "assets": ["acme/portal", *left],
        **({"container_repo_name": IMAGE} if image else {}),
    }
    signal.decision = {
        "outcome": "case",
        "reconcile": {"keys": ["acme/portal"], "assets": ["acme/portal"], "unmatched_assets": left},
    }
    return signal


@pytest.mark.parametrize("image", [True, False], ids=["image", "no-image"])
async def test_an_unread_image_holds_the_inventory_close_until_its_source_closes_the_issue(
    image: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _finding(org, "1", image=image), state="analyzing")
        case.remediation_kind, case.product_label, case.fixed_versions = "patch", "lodash", {"lodash": "4.17.21"}
        await _inventory(session, org, _row("acme/portal", "github", "42"))

        members = await versions.patch_member_rows(session, case)
        assert members is not None
        repository = next(r for r in members[1] if r["name"] == "acme/portal")
        assert [r for r in members[1] if r is not repository] == ([{"name": IMAGE, "image": True}] if image else [])

        async def on_the_fix(*_a: Any, **kw: Any) -> dict[str, Any]:
            device = {"versions": ["4.17.21"], "status": "fixed", "sources": ["github"]}
            asset = repository["asset_id"]
            return {
                "versions": [{"version": "4.17.21", "asset_count": 1, "asset_ids": [asset], "sources": ["github"]}],
                "fixed_version": kw["fixed_version"],
                "devices": {asset: device},
            }

        monkeypatch.setattr(versions, "read_running_versions", on_the_fix)
        assert await versions.fixed_in_inventory(session, case) is not image
        closed = await member_close.close_signal_members(
            session, organization_id=org, provider="aikido", external_id="1", now=NOW
        )
        assert closed == 1 and case.state == "resolved", "the source closing the issue closes the case"


async def test_an_id_only_the_stored_decision_holds_is_no_member_of_a_patch_case() -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        finding = _finding(org, "1", image=True)
        stored = ["portal", "1230000", IMAGE, "7650000"]
        finding.decision = {
            **finding.decision,
            "reconcile": {**finding.decision["reconcile"], "unmatched_assets": stored},
        }
        case = await _case(session, finding, state="analyzing")
        await _inventory(session, org, _row("acme/portal", "github", "42"))
        members = await versions.patch_member_rows(session, case)
        assert members is not None
        assert {r["name"] for r in members[1]} == {"acme/portal", IMAGE}
        assert {"name": IMAGE, "image": True} in members[1]


async def test_an_image_the_inventory_reads_later_is_an_asset_row() -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _finding(org, "1", image=True), state="analyzing")
        await _inventory(session, org, _row("acme/portal", "github", "42"), _row(IMAGE, "registry", "43"))
        members = await versions.patch_member_rows(session, case)
        assert members is not None
        assert {r["name"] for r in members[1]} == {"acme/portal", IMAGE}
        assert all(r.get("asset_id") for r in members[1])


async def test_an_aikido_id_reads_only_the_records_of_source_aikido() -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        session.add(Organization(id=org, name="Org", role="primary"))
        await session.flush()
        await _inventory(
            session, org, _row("Other/unrelated", "gitlab", "1234567"), _row("Portal", "aikido", "1234567")
        )
        found = await store._evidence_inventory_rows(session, org, [], vendor_source="aikido", vendor_ids=["1234567"])
        assert [a.name for a in found] == ["Portal"]
