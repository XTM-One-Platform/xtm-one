"""Software as an entity of the asset store, on PostgreSQL (#1495).

A rebuild creates one software per vendor and product with its versions, links
every installation to its version, keeps the software id across rebuilds,
writes the dependency edges an SBOM gives, answers the assets where a version
is present directly or through a dependency, and removes a synced software
nothing installs any more while a hand-typed one stays.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import pytest
from app.models.organization import Organization
from app.models.organization_asset import (OrganizationAsset,
                                           OrganizationAssetSbom,
                                           OrganizationAssetSoftware,
                                           OrganizationSoftware)
from app.models.organization_profile import OrganizationProfileRecord
from app.services.inventory import asset_store as store
from app.services.inventory import software_store as sw
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

HOST = {
    "name": "web-02",
    "category": "host",
    "source": "openaev",
    "external_id": "a-10",
    "software": [
        {"vendor": "Google", "product": "Chrome", "version": "131.0"},
        {"vendor": "google", "product": "chrome", "version": ""},
    ],
}
HOST_2 = {
    "name": "web-03",
    "category": "host",
    "source": "openaev",
    "external_id": "a-11",
    "software": [{"vendor": "Google", "product": "Chrome", "version": "131.0"}],
}
APP = {
    "bomFormat": "CycloneDX",
    "metadata": {"component": {"name": "web-app", "version": "2.0"}},
    "components": [
        {
            "bom-ref": "app",
            "name": "web-app",
            "version": "2.0",
            "components": [{"bom-ref": "ossl", "type": "library", "name": "openssl", "version": "3.0.15"}],
        },
        {"bom-ref": "z", "type": "library", "name": "zlib", "version": "1.3.1"},
    ],
    "dependencies": [{"ref": "app", "dependsOn": ["ossl"]}, {"ref": "ossl", "dependsOn": ["z"]}],
}


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("orgsoftware", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _setup(session: AsyncSession, rows: list[dict[str, Any]]) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    session.add(
        OrganizationProfileRecord(organization_id=org.id, revision=1, profile={"assets_exposure": rows}, source="api")
    )
    await session.flush()
    await store.ensure_built(session)
    await session.commit()
    return org.id


async def _profile(session: AsyncSession, org: uuid.UUID, version: int, rows: list[dict[str, Any]]) -> None:
    # One profile row per organization since #5187: a later save rewrites it at the next revision.
    row = (
        await session.execute(select(OrganizationProfileRecord).where(OrganizationProfileRecord.organization_id == org))
    ).scalar_one_or_none()
    if row is None:
        row = OrganizationProfileRecord(organization_id=org, source="api")
        session.add(row)
    row.revision = version
    row.profile = {"assets_exposure": rows}
    await session.flush()
    await store.ensure_built(session, org)
    await session.commit()


async def test_a_rebuild_creates_software_with_versions_and_links_every_installation() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST, HOST_2])
        page = await sw.list_software(session, org)
        unlinked = (
            await session.execute(
                select(OrganizationAssetSoftware.id).where(OrganizationAssetSoftware.software_version_id.is_(None))
            )
        ).all()
        chrome = page.items[0]
        detail = await sw.get_software(session, org, uuid.UUID(chrome["id"]))
    assert page.total == 1
    assert chrome["name"] == "Google Chrome" and chrome["origin"] == "synced" and not chrome["editable"]
    assert chrome["version_count"] == 2 and chrome["asset_count"] == 2 and chrome["has_unknown_version"]
    assert unlinked == []
    assert detail is not None
    assert {v["version"]: v["asset_count"] for v in detail["versions"]} == {"131.0": 2, "unknown": 1}
    assert detail["installations"]["total"] == 3


async def test_the_installations_page_searches_by_asset_name_and_keeps_the_whole_asset_count() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST, HOST_2])
        chrome = uuid.UUID((await sw.list_software(session, org)).items[0]["id"])
        found = await sw.get_software(session, org, chrome, installations_q="WEB-03")
        none = await sw.get_software(session, org, chrome, installations_q="db-")
    assert found is not None and none is not None
    assert [i["asset_name"] for i in found["installations"]["items"]] == ["web-03"]
    assert found["installations"]["total"] == 1 and found["asset_count"] == 2
    assert none["installations"]["items"] == [] and none["installations"]["total"] == 0


async def test_the_asset_page_names_the_software_of_every_row() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        chrome = (await sw.list_software(session, org)).items[0]
        asset_id = (await session.execute(select(OrganizationAsset.id))).scalar_one()
        detail = await store.get_asset(session, org, asset_id)
    assert detail is not None
    assert {s["software_id"] for s in detail["software"]["items"]} == {chrome["id"]}


async def test_the_software_id_survives_a_rebuild_and_unused_synced_software_goes() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        first = (await sw.list_software(session, org)).items[0]["id"]
        session.add(
            OrganizationSoftware(
                organization_id=org,
                vendor="Acme",
                product="Portal",
                vendor_key="acme",
                product_key="portal",
                name="Acme Portal",
                name_key="acme portal",
                origin="manual",
                software_type="saas",
            )
        )
        await session.commit()
        await _profile(session, org, 2, [{**HOST, "name": "web-02b"}])
        again = {s["name"]: s["id"] for s in (await sw.list_software(session, org)).items}
        await _profile(session, org, 3, [{**HOST, "software": []}])
        left = {s["name"]: s["origin"] for s in (await sw.list_software(session, org)).items}
    assert again["Google Chrome"] == first
    assert left == {"Acme Portal": "manual"}


async def test_an_sbom_gives_dependency_edges_and_the_assets_of_a_version_through_them() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [{"name": "repo-1", "category": "host", "source": "openaev", "external_id": "r1"}])
        asset_id = (await session.execute(select(OrganizationAsset.id))).scalars().one()
        await store.import_sbom(session, org, asset_id, data=json.dumps(APP).encode())
        await session.commit()
        items = {s["name"]: s for s in (await sw.list_software(session, org)).items}
        ossl = await sw.get_software(session, org, uuid.UUID(items["openssl"]["id"]))
        zlib = await sw.get_software(session, org, uuid.UUID(items["zlib"]["id"]))
        assert ossl is not None and zlib is not None
        zlib_version = uuid.UUID(zlib["versions"][0]["id"])
        direct = await sw.assets_of_version(session, org, zlib_version, through_dependencies=False)
        through = await sw.assets_of_version(session, org, zlib_version)
    # The SBOM's component type is the software's type (UX round 1, B2): libraries are not applications.
    assert (items["openssl"]["type"], items["zlib"]["type"], items["web-app"]["type"]) == (
        "library",
        "library",
        "application",
    )
    assert {(d["software_name"], d["kind"]) for d in ossl["depends_on"]} == {
        ("zlib", "depends_on"),
        ("web-app", "bundled_in"),
    }
    assert {(d["software_name"], d["kind"]) for d in ossl["used_by"]} == {("web-app", "depends_on")}
    assert [u["software_name"] for u in zlib["used_by"]] == ["openssl"]
    assert direct is not None and direct.total == 1 and direct.items[0]["via"] is None
    assert through is not None and through.total == 3
    assert {i["via"] for i in through.items} == {None, "openssl 3.0.15", "web-app 2.0"}


def _repo(external_id: str, *packages: tuple[str, str]) -> dict[str, Any]:
    return {
        "name": f"repo-{external_id}",
        "category": "host",
        "source": "openaev",
        "external_id": external_id,
        "software": [
            {"vendor": "", "product": name, "version": purl.rsplit("@", 1)[1], "purl": purl} for name, purl in packages
        ],
    }


async def test_same_name_packages_of_two_ecosystems_are_two_software_with_their_own_counts() -> None:
    """#3910: npm tar on A and B, cargo tar on C; uuid 1.0.0 on npm (A) and on cargo (C)."""
    rows = [
        _repo("a", ("tar", "pkg:npm/tar@7.5.24"), ("uuid", "pkg:npm/uuid@1.0.0")),
        _repo("b", ("tar", "pkg:npm/tar@7.5.24")),
        _repo("c", ("tar", "pkg:cargo/tar@0.4.46"), ("uuid", "pkg:cargo/uuid@1.0.0")),
    ]
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, rows)
        items = {(s["name"], s["ecosystem"]): s for s in (await sw.list_software(session, org)).items}
        details = {key: await sw.get_software(session, org, uuid.UUID(s["id"])) for key, s in items.items()}
        unlinked = (
            await session.execute(
                select(OrganizationAssetSoftware.id).where(OrganizationAssetSoftware.software_version_id.is_(None))
            )
        ).all()
    assert set(items) == {("tar", "npm"), ("tar", "cargo"), ("uuid", "npm"), ("uuid", "cargo")}
    assert (items[("tar", "npm")]["asset_count"], items[("tar", "cargo")]["asset_count"]) == (2, 1)
    assert (items[("tar", "npm")]["purl"], items[("tar", "cargo")]["purl"]) == ("pkg:npm/tar", "pkg:cargo/tar")
    npm_uuid, cargo_uuid = details[("uuid", "npm")], details[("uuid", "cargo")]
    assert npm_uuid is not None and cargo_uuid is not None
    assert [(v["version"], v["purl"], v["ecosystem"], v["asset_count"]) for v in npm_uuid["versions"]] == [
        ("1.0.0", "pkg:npm/uuid@1.0.0", "npm", 1)
    ]
    assert [(v["version"], v["purl"], v["ecosystem"], v["asset_count"]) for v in cargo_uuid["versions"]] == [
        ("1.0.0", "pkg:cargo/uuid@1.0.0", "cargo", 1)
    ]
    assert unlinked == []


async def test_a_mixed_record_stored_before_the_ecosystem_key_is_split_with_no_installation_lost() -> None:
    """#3910: a record of the old key (no ecosystem) keeps its id for its own purl's ecosystem."""
    rows = [_repo("a", ("tar", "pkg:npm/tar@7.5.24")), _repo("c", ("tar", "pkg:cargo/tar@0.4.46"))]
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, rows)
        npm = (
            await session.execute(select(OrganizationSoftware).where(OrganizationSoftware.ecosystem == "npm"))
        ).scalar_one()
        npm_id = npm.id
        # The state an older build left: one record, no ecosystem, the cargo record folded into it.
        await session.execute(sa_delete(OrganizationSoftware).where(OrganizationSoftware.ecosystem == "cargo"))
        npm.ecosystem = ""
        await session.commit()
        assert await sw.has_legacy_package_record(session, org)
        assert await store.rebuild_if_needed(session, org)
        await session.commit()
        after = {(s.ecosystem, s.id) for s in (await session.execute(select(OrganizationSoftware))).scalars()}
        unlinked = (
            await session.execute(
                select(OrganizationAssetSoftware.id).where(OrganizationAssetSoftware.software_version_id.is_(None))
            )
        ).all()
        legacy_left = await sw.has_legacy_package_record(session, org)
    assert ("npm", npm_id) in after and {e for e, _ in after} == {"npm", "cargo"}
    assert unlinked == [] and not legacy_left


# ── Slice 1b: an administrator's writes ───────────────────────────────────────────

PORTAL_CPE = "cpe:2.3:a:acme:portal:*:*:*:*:*:*:*:*"


async def test_a_hand_typed_software_takes_its_cpe_override_and_survives_a_rebuild() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        made = await sw.create_software(
            session, org, vendor="Acme", product="Portal", software_type="saas", cpe=PORTAL_CPE, name="Portal"
        )
        await session.commit()
        await _profile(session, org, 2, [{**HOST, "name": "web-02b"}])
        kept = await sw.get_software(session, org, uuid.UUID(made["id"]))
        with pytest.raises(sw.SoftwareError) as twice:
            await sw.create_software(session, org, vendor="acme", product="PORTAL")
        with pytest.raises(sw.SoftwareError) as bad_cpe:
            await sw.create_software(session, org, vendor="Acme", product="Other", cpe="acme portal")
    assert made["origin"] == "manual" and made["editable"] and made["type"] == "saas"
    assert made["cpe"] == PORTAL_CPE and made["cpe_state"] == "override"
    assert kept is not None and kept["name"] == "Portal" and kept["cpe"] == PORTAL_CPE
    assert twice.value.status == 409 and bad_cpe.value.status == 422


async def test_the_matcher_reads_synced_and_hand_typed_software_with_their_versions() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST, HOST_2])
        await sw.create_software(session, org, vendor="Acme", product="Portal", software_type="saas", cpe=PORTAL_CPE)
        await session.commit()
        software = await sw.matcher_software(session, org)
    by_product = {s["product"]: s for s in software}
    assert set(by_product) == {"Chrome", "Portal"}
    assert sorted(by_product["Chrome"]["versions"]) == ["131.0", "unknown"]
    assert by_product["Portal"]["cpe"] == PORTAL_CPE and by_product["Portal"]["versions"] == []
    entries = {e["label"]: e for e in sw.matcher_entries(software)}
    assert entries["Google Chrome"]["version"] == "131.0"
    assert entries["Acme Portal"]["cpe"] == PORTAL_CPE


async def test_a_filter_with_several_values_answers_any_of_them() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        await sw.create_software(session, org, vendor="Acme", product="Portal", software_type="saas", cpe=PORTAL_CPE)
        await session.commit()
        both = await sw.list_software(session, org, origin=["manual", "synced"])
        hand = await sw.list_software(session, org, origin=["manual"], cpe_state=["override", "reported"])
        none = await sw.list_software(session, org, software_type=["firmware", "library"])
    assert both.total == 2
    assert [s["product"] for s in hand.items] == ["Portal"]
    assert none.total == 0


async def test_the_facets_count_each_value_given_the_other_filters_5261() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        await sw.create_software(session, org, vendor="Acme", product="Portal", software_type="saas", cpe=PORTAL_CPE)
        await sw.create_software(session, org, vendor="Splunk", product="Enterprise", source="openaev")
        await session.commit()
        every = await sw.software_facets(session, org)
        hand = await sw.software_facets(session, org, filters={"origin": ["manual"]})
        from_openaev = await sw.list_software(session, org, source=["openaev"])
    counts = {name: {f["value"]: f["count"] for f in values} for name, values in every.items()}
    assert list(every) == list(sw.FACET_FIELDS)
    assert counts["origin"]["manual"] == 2 and counts["origin"]["synced"] >= 1
    # The synced Chrome of the OpenAEV host and the Enterprise the OpenAEV import declared.
    assert counts["source"]["manual"] == 1 and counts["source"]["openaev"] == 2
    # A facet ignores its own pick (OR within), the others apply it (AND across).
    hand_counts = {name: {f["value"]: f["count"] for f in values} for name, values in hand.items()}
    assert hand_counts["origin"] == counts["origin"]
    assert sum(hand_counts["type"].values()) == 2
    by_product = {s["product"]: s for s in from_openaev.items}
    assert sorted(by_product) == ["Chrome", "Enterprise"]
    assert by_product["Enterprise"]["origin"] == "manual" and by_product["Enterprise"]["sources"] == ["openaev"]


async def test_a_software_added_by_hand_keeps_its_version_and_is_counted_as_entered_by_hand_5261() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        made = await sw.create_software(session, org, vendor="Elastic", product="Kibana", version="8.15.0")
        await session.commit()
        with pytest.raises(sw.SoftwareError) as twice:
            await sw.create_software(session, org, vendor="Elastic", product="Kibana")
        await session.rollback()
        one = await sw.list_software(session, org, origin=["manual"])
        facets = await sw.software_facets(session, org)
    assert twice.value.status == 409
    assert [s["id"] for s in one.items] == [made["id"]] and one.items[0]["version_count"] == 1
    assert {f["value"]: f["count"] for f in facets["origin"]}["manual"] == one.total


async def test_a_synced_software_is_read_only_but_for_its_cpe_override() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        chrome = uuid.UUID((await sw.list_software(session, org)).items[0]["id"])
        with pytest.raises(sw.SoftwareError) as rename:
            await sw.update_software(session, org, chrome, {"name": "Browser"})
        with pytest.raises(sw.SoftwareError) as delete:
            await sw.delete_software(session, org, chrome)
        with pytest.raises(sw.SoftwareError) as attach:
            await sw.attach_software(session, org, chrome, uuid.uuid4())
        cpe = "cpe:2.3:a:google:chrome:*:*:*:*:*:*:*:*"
        after, changed = await sw.update_software(session, org, chrome, {"cpe_override": cpe})
        await session.commit()
        await _profile(session, org, 2, [{**HOST, "name": "web-02b"}])
        rebuilt = await sw.get_software(session, org, chrome)
    assert rename.value.status == 422 and delete.value.status == 422 and attach.value.status == 422
    assert changed == {"cpe_override": ["", cpe]} and after["cpe_state"] == "override"
    assert rebuilt is not None and rebuilt["cpe"] == cpe and rebuilt["cpe_state"] == "override"


async def test_a_hand_attachment_follows_the_asset_through_rebuilds_and_detaches() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        asset_id = (await session.execute(select(OrganizationAsset.id))).scalars().one()
        made = await sw.create_software(session, org, vendor="Acme", product="Agent", cpe="")
        soft_id = uuid.UUID(made["id"])
        first = await sw.attach_software(session, org, soft_id, asset_id, version="4.2")
        again = await sw.attach_software(session, org, soft_id, asset_id, version="4.2")
        await store.rebuild_from_profile(session, org)
        await session.commit()
        await _profile(session, org, 2, [{**HOST, "name": "web-02b"}])
        attached = await sw.get_software(session, org, soft_id)
        with pytest.raises(sw.SoftwareError) as unknown_asset:
            await sw.attach_software(session, org, soft_id, uuid.uuid4())
        removed = await sw.detach_software(session, org, soft_id, asset_id)
        await store.rebuild_from_profile(session, org)
        await session.commit()
        detached = await sw.get_software(session, org, soft_id)
        docs = (await session.execute(select(OrganizationAssetSbom))).scalars().all()
    assert first["added"] and not again["added"]
    assert attached is not None and attached["asset_count"] == 1
    assert [i["version"] for i in attached["installations"]["items"]] == ["4.2"]
    assert attached["installations"]["items"][0]["sources"] == ["manual"]
    assert unknown_asset.value.status == 404 and removed == 1
    assert detached is not None and detached["asset_count"] == 0 and detached["origin"] == "manual"
    assert docs == []


async def test_attach_by_name_types_the_software_once_and_refuses_a_synced_one() -> None:  # #4025
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        asset_id = (await session.execute(select(OrganizationAsset.id))).scalars().one()
        first = await sw.attach_software_by_name(
            session, org, asset_id, vendor="Elastic", product="Kibana", version="8.15.0"
        )
        again = await sw.attach_software_by_name(
            session, org, asset_id, vendor="elastic", product=" Kibana ", version="8.15.1"
        )
        await store.rebuild_from_profile(session, org)
        await session.commit()
        found = await sw.software_by_name(session, org, "Elastic", "Kibana")
        assert found is not None
        attached = await sw.get_software(session, org, found.id)
        with pytest.raises(sw.SoftwareError) as synced:
            await sw.attach_software_by_name(session, org, asset_id, vendor="Google", product="Chrome")
    assert first["created"] and not again["created"]
    assert first["software_id"] == again["software_id"] == str(found.id)
    assert attached is not None and sorted(i["version"] for i in attached["installations"]["items"]) == [
        "8.15.0",
        "8.15.1",
    ]
    assert synced.value.status == 422


async def test_deleting_a_hand_typed_software_removes_its_attachments() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        asset_id = (await session.execute(select(OrganizationAsset.id))).scalars().one()
        made = await sw.create_software(session, org, vendor="Acme", product="Agent")
        await sw.attach_software(session, org, uuid.UUID(made["id"]), asset_id)
        await store.rebuild_from_profile(session, org)
        gone = await sw.delete_software(session, org, uuid.UUID(made["id"]))
        await store.rebuild_from_profile(session, org)
        await session.commit()
        names = [s["name"] for s in (await sw.list_software(session, org)).items]
    assert gone["detached"] == 1
    assert names == ["Google Chrome"]


async def test_hand_typed_packages_of_two_ecosystems_attach_detach_and_delete_apart() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        asset_id = (await session.execute(select(OrganizationAsset.id))).scalars().one()
        npm = uuid.UUID((await sw.create_software(session, org, vendor="", product="tar", purl="pkg:npm/tar"))["id"])
        cargo = uuid.UUID(
            (await sw.create_software(session, org, vendor="", product="tar", purl="pkg:cargo/tar"))["id"]
        )
        await sw.attach_software(session, org, npm, asset_id, version="6.2.1")
        cargo_first = await sw.attach_software(session, org, cargo, asset_id, version="6.2.1")
        removed = await sw.detach_software(session, org, npm, asset_id)
        await store.rebuild_from_profile(session, org)
        await session.commit()
        npm_after = await sw.get_software(session, org, npm)
        cargo_after = await sw.get_software(session, org, cargo)
        gone = await sw.delete_software(session, org, npm)
        await store.rebuild_from_profile(session, org)
        await session.commit()
        cargo_kept = await sw.get_software(session, org, cargo)
    assert cargo_first["added"] and removed == 1
    assert npm_after is not None and npm_after["asset_count"] == 0
    assert cargo_after is not None and cargo_after["asset_count"] == 1
    assert gone["detached"] == 0
    assert cargo_kept is not None and cargo_kept["asset_count"] == 1 and cargo_kept["ecosystem"] == "cargo"


async def test_a_purl_change_moves_a_hand_typed_software_and_its_attachments_to_the_new_ecosystem() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        asset_id = (await session.execute(select(OrganizationAsset.id))).scalars().one()
        soft_id = uuid.UUID(
            (await sw.create_software(session, org, vendor="", product="tar", purl="pkg:npm/tar"))["id"]
        )
        other = uuid.UUID((await sw.create_software(session, org, vendor="", product="tar", purl="pkg:pypi/tar"))["id"])
        await sw.attach_software(session, org, soft_id, asset_id, version="1.0")
        after, changed = await sw.update_software(session, org, soft_id, {"purl": "pkg:cargo/tar"})
        with pytest.raises(sw.SoftwareError) as clash:
            await sw.update_software(session, org, other, {"purl": "pkg:cargo/tar"})
        await store.rebuild_from_profile(session, org)
        await session.commit()
        moved = await sw.get_software(session, org, soft_id)
    assert after["ecosystem"] == "cargo" and changed["purl"] == ["pkg:npm/tar", "pkg:cargo/tar"]
    assert clash.value.status == 409
    assert moved is not None and moved["asset_count"] == 1 and moved["purl"] == "pkg:cargo/tar"


async def test_the_csv_export_lists_the_software_and_neutralises_formulas() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, [HOST])
        await sw.create_software(session, org, vendor="", product="=HYPERLINK(1)")
        await session.commit()
        body = await sw.software_csv(session, org)
    lines = body.splitlines()
    assert lines[0] == ",".join(sw.CSV_COLUMNS)
    assert len(lines) == 3
    assert any(line.startswith("'=HYPERLINK(1)") for line in lines[1:])
    assert any(line.startswith("Google Chrome,Google,Chrome,application") for line in lines[1:])
