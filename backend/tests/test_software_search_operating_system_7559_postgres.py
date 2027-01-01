# SPDX-License-Identifier: Apache-2.0

"""#7559 on PostgreSQL: a software search limited to operating systems finds them, and an empty answer says why.

A device inventory lists ``windows_11`` beside the programs and types neither; a macOS host or a server whose
software list is empty holds its system on the asset alone. Both answered a bare zero to
``search_software("Windows", software_type=["operating_system"])``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_asset import OrganizationSoftware
from app.models.organization_profile import OrganizationProfileRecord
from app.services.inventory import asset_records, query
from app.services.inventory import asset_store as store
from app.services.inventory import software_store as sw
from app.services.inventory.connectors.microsoft import defender_software_by_machine
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

SYSTEMS = ["operating_system"]


def _defender(machine: str, *names: str) -> list[dict[str, Any]]:
    """The software of one machine as the Defender export gives it."""
    rows = [
        {"deviceId": machine, "softwareVendor": "microsoft", "softwareName": name, "softwareVersion": "10.0.1"}
        for name in names
    ]
    return defender_software_by_machine(rows)[machine]


def _host(name: str, os_family: str, software: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "category": "host",
        "source": "defender",
        "external_id": f"defender-{name}",
        "os_family": os_family,
        "software": software or [],
    }


ROWS = [
    _host("ws-1", "Windows", _defender("m1", "windows_11", "windows_defender", "edge")),
    _host("srv-1", "Windows"),
    _host("mac-1", "macOS"),
    _host("mac-2", "macOS"),
    # A build pulls in the cargo crate named like the system (#6011), an SBOM types its own components.
    _host(
        "ci-1",
        "Linux",
        [
            {"vendor": "", "product": "windows", "version": "0.58.0", "purl": "pkg:cargo/windows@0.58.0"},
            {"vendor": "microsoft", "product": "windows_10", "version": "10.0.2", "type": "application"},
        ],
    ),
]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("software7559", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _setup(session: AsyncSession, rows: list[dict[str, Any]] = ROWS) -> uuid.UUID:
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


async def _types(session: AsyncSession, org: uuid.UUID) -> dict[tuple[str, str], str]:
    found = await query.search_software(session, org, limit=50)
    return {(item["product"], item["ecosystem"]): item["type"] for item in found["items"]}


async def test_a_synced_operating_system_is_found_by_its_type() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        found = await query.search_software(session, org, query="Windows", software_type=SYSTEMS)
        types = await _types(session, org)
    assert [(i["product"], i["type"]) for i in found["items"]] == [("windows_11", "operating_system")]
    assert "hint" not in found
    assert types[("windows_defender", "")] == types[("edge", "")] == "application"
    # A language package named like the system and a type a source declares keep theirs.
    assert types[("windows", "cargo")] == "application"
    assert types[("windows_10", "")] == "application"


async def test_a_record_stored_as_an_application_is_typed_at_the_next_sync_and_a_hand_typed_one_is_not() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        await session.execute(update(OrganizationSoftware).values(software_type="application"))
        await sw.create_software(
            session, org, vendor="Microsoft", product="Windows Server 2022", software_type="application"
        )
        await session.commit()
        await asset_records._sync_software(session, org)
        await session.commit()
        types = await _types(session, org)
    assert types[("windows_11", "")] == "operating_system"
    assert types[("Windows Server 2022", "")] == "application"


async def test_an_empty_answer_says_what_the_filters_removed() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        typed = await query.search_software(session, org, query="edge", software_type=SYSTEMS)
        by_vendor = await query.search_software(session, org, query="edge", vendor="Acme")
    for none in (typed, by_vendor):
        assert none["total"] == 0 and none["items"] == []
        assert none["without_filters"] == {"total": 1, "types": {"application": 1}}
        assert "matches 1 software (application: 1)" in none["hint"]
        assert "operating_system" not in none and "coverage" in none


@pytest.mark.parametrize(
    ("text", "vendor", "family", "assets"),
    [
        ("macOS", "", "macOS", 2),
        ("macOS 26.1", "Apple", "macOS", 2),
        ("Windows Server", "", "Windows", 2),
        ("Windows Server 2012 R2", "Microsoft Corporation", "Windows", 2),
    ],
)
@pytest.mark.parametrize("software_type", [(), SYSTEMS])
async def test_an_operating_system_held_on_the_assets_is_pointed_to(
    text: str, vendor: str, family: str, assets: int, software_type: list[str]
) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        none = await query.search_software(session, org, query=text, vendor=vendor, software_type=software_type)
        system = none["operating_system"]
        listed = await query.search_assets(session, org, os_family=system["os_family"])
    assert none["total"] == 0
    assert (system["family"], system["assets"]) == (family, assets)
    assert listed["total"] == assets
    assert f"servers and workstations: {assets}." in none["hint"]
    assert "search_assets(os_family=...)" in none["hint"]
    assert f'find_assets_running(product="{family}")' in none["hint"]
    assert "without_filters" not in none


@pytest.mark.parametrize(
    ("text", "vendor"), [("Oracle Java SE", ""), ("iOS", "Cisco"), ("Android", ""), ("Windows Admin Center", "")]
)
async def test_an_absent_product_keeps_the_plain_hint_and_the_coverage(text: str, vendor: str) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        none = await query.search_software(session, org, query=text, vendor=vendor, software_type=SYSTEMS)
    assert none["total"] == 0 and none["hint"] == query.NO_SOFTWARE_HINT
    assert none["coverage"]["uncovered"]
    assert "without_filters" not in none and "operating_system" not in none


@pytest.mark.parametrize(
    ("vendor", "product", "ecosystem", "expected"),
    [
        ("microsoft", "windows_server_2019", "", "operating_system"),
        ("Microsoft Corporation", "Windows 11", "", "operating_system"),
        ("apple", "mac_os", "", "operating_system"),
        ("Apple Inc.", "iOS", "", "operating_system"),
        ("cisco", "ios", "", "application"),
        ("Acme", "Windows", "", "application"),
        ("microsoft", "windowscommunicationsapps", "", "application"),
        ("", "windows", "cargo", "application"),
    ],
)
def test_the_type_read_from_a_name(vendor: str, product: str, ecosystem: str, expected: str) -> None:
    assert sw.undeclared_type(vendor, product, ecosystem) == expected
