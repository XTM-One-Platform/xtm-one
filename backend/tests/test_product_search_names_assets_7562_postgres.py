# SPDX-License-Identifier: Apache-2.0

"""#7562 on PostgreSQL: a product search that finds nothing names the assets that carry the product's name.

A server named ``esxi-001.example.com`` with no operating system and no software recorded was never mentioned
by the two empty answers of ``search_software`` and ``find_assets_running``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationSoftware
from app.services.builtin_tools.ctem_relevance import CallRows, rows_behind_clean_read
from app.services.inventory import query as q
from app.tools.base import FinalizeTurnCall
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

SERVER = "esxi-001.example.com"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("named7562", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _organization(session: AsyncSession, *, role: str = "primary") -> uuid.UUID:
    relationship = None if role == "primary" else "customer"
    org = Organization(id=uuid.uuid4(), name=role, role=role, relationship=relationship)
    session.add(org)
    await session.flush()
    return org.id


def _asset(org: uuid.UUID, name: str, category: str = "host", **fields: str) -> OrganizationAsset:
    return OrganizationAsset(
        id=uuid.uuid4(),
        organization_id=org,
        canonical_key=name.lower(),
        name=name,
        name_key=name.lower(),
        fields={
            field: {"value": value, "source": "fixture", "external_id": "", "candidates": []}
            for field, value in {"category": category, **fields}.items()
        },
    )


def _software(org: uuid.UUID, vendor: str, product: str, ecosystem: str = "") -> OrganizationSoftware:
    return OrganizationSoftware(
        organization_id=org,
        name=f"{vendor} {product}".strip(),
        name_key=f"{vendor} {product}".strip().lower(),
        vendor=vendor,
        product=product,
        vendor_key=vendor.lower(),
        product_key=product.lower(),
        ecosystem=ecosystem,
    )


async def _both(session: AsyncSession, org: uuid.UUID, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The two empty answers on *text*; each one's zero is checked here."""
    searched = await q.search_software(session, org, query=text)
    running = await q.find_assets_running(session, org, product=text)
    for answer in (searched, running):
        assert answer["total"] == 0 and answer["items"] == []
    return searched, running


async def test_both_empty_answers_name_the_asset_with_its_category() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        server = _asset(org, SERVER)
        session.add_all([server, _asset(org, "web-1")])
        await session.commit()
        answers = await _both(session, org, "ESXi")
        listed = await q.search_assets(session, org, query="esxi")
    assert listed["total"] == 1
    for answer in answers:
        assert answer["assets_named"] == {
            "total": 1,
            "words": ["esxi"],
            "categories": {"host": 1},
            "items": [{"id": str(server.id), "name": SERVER, "category": "host"}],
        }
        assert "1 asset carries" in answer["hint"] and "get_asset" in answer["hint"]
        assert "coverage" in answer
    assert answers[0]["hint"].endswith(q.NO_SOFTWARE_HINT)


async def test_no_asset_with_that_text_leaves_both_answers_as_they_were() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        session.add(_asset(org, SERVER))
        await session.commit()
        searched, running = await _both(session, org, "FortiOS")
    assert set(searched) == {"items", "total", "offset", "limit", "next_offset", "hint", "coverage"}
    assert searched["hint"] == q.NO_SOFTWARE_HINT
    assert "assets_named" not in running and "hint" not in running
    assert running["similar_products"] == [] and "coverage" in running


async def test_a_software_found_adds_no_asset_name() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        session.add_all([_asset(org, SERVER), _software(org, "VMware", "ESXi")])
        await session.commit()
        found = await q.search_software(session, org, query="ESXi")
        filtered = await q.search_software(session, org, query="ESXi", software_type=["library"])
        running = await q.find_assets_running(session, org, product="ESXi")
    assert found["total"] == 1
    assert filtered["total"] == 0 and filtered["without_filters"]["total"] == 1
    assert running["products_matched"] == ["VMware ESXi"]
    for answer in (found, filtered, running):
        assert "assets_named" not in answer


async def test_an_owner_or_a_device_user_is_never_matched() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        session.add_all([_asset(org, "ws-1", asset_owner="Jenkins Doe"), _asset(org, "ws-2", device_user="jenkins")])
        await session.commit()
        listed = await q.search_assets(session, org, query="jenkins")
        answers = await _both(session, org, "Jenkins")
    assert listed["total"] == 2
    assert all("assets_named" not in answer for answer in answers)


async def test_many_assets_are_counted_exactly_and_listed_shortly_systems_before_repositories() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        session.add_all(_asset(org, f"a/infoblox-{n}", "source_code") for n in range(11))
        session.add(_asset(org, "z-infoblox-1", "network_device"))
        await session.commit()
        answers = await _both(session, org, "Infoblox")
    for answer in answers:
        named = answer["assets_named"]
        assert named["total"] == 12 and named["categories"] == {"network_device": 1, "source_code": 11}
        assert len(named["items"]) == q.MAX_ASSETS_NAMED
        assert named["items"][0]["name"] == "z-infoblox-1"
        assert "12 assets carry" in answer["hint"]


async def test_another_organization_is_never_counted_nor_named() -> None:
    async with _database() as sessions, sessions() as session:
        org, other = await _organization(session), await _organization(session, role="tracked")
        session.add_all([_asset(other, SERVER), _asset(org, "web-1")])
        await session.commit()
        answers = await _both(session, org, "ESXi")
    assert all("assets_named" not in answer for answer in answers)


@pytest.mark.parametrize(
    ("text", "words", "names"),
    [
        # The whole text first, its separators folded as the software search folds them.
        ("Build Server", ["build server"], ["build-server-1"]),
        # Then the words no recorded software carries: "VMware" and "Server" name other products here.
        ("VMware ESXi", ["esxi"], [SERVER]),
        ("VMware ESXi 8.0", ["esxi"], [SERVER]),
        ("Acme ESXi Server", ["esxi"], [SERVER]),
        # A language package does not make its name a common word.
        ("Atlassian Confluence", ["confluence"], ["confluence01"]),
        # A word is never looked for inside another one, and a short or numeric one is left out.
        ("Admin Center", None, []),
        ("Exchange 2019 SE", None, []),
        ("VMware Server", None, []),
        # A text of one or two characters must be a word of the name.
        ("F5", ["f5"], ["f5-lb-1"]),
        ("Go", None, []),
        # A LIKE wildcard is a character.
        ("es%i", None, []),
    ],
)
async def test_which_names_a_text_matches(text: str, words: list[str] | None, names: list[str]) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        hosts = [
            SERVER,
            "build-server-1",
            "confluence01",
            "datacenter-1",
            "se-2019-1",
            "f5-lb-1",
            "google-1",
            "vmware-1",
        ]
        session.add_all(_asset(org, name) for name in hosts)
        session.add_all(
            [
                _software(org, "VMware", "Tools"),
                _software(org, "Microsoft", "SQL Server"),
                _software(org, "", "confluence", ecosystem="npm"),
            ]
        )
        await session.commit()
        answers = await _both(session, org, text)
    for answer in answers:
        named = answer.get("assets_named") or {}
        assert named.get("words") == words
        assert [item["name"] for item in named.get("items", [])] == names


async def test_the_vendor_asked_is_not_a_word_of_the_product() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        session.add_all([_asset(org, SERVER), _asset(org, "vmware-1")])
        await session.commit()
        answer = await q.find_assets_running(session, org, product="VMware ESXi", vendor="VMware")
    assert answer["assets_named"]["words"] == ["esxi"] and answer["assets_named"]["total"] == 1


async def test_an_operating_system_answer_is_unchanged() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        session.add_all([_asset(org, "macos-builder"), _asset(org, "mac-1", os_family="macOS")])
        await session.commit()
        searched = await q.search_software(session, org, query="macOS")
        running = await q.find_assets_running(session, org, product="macOS")
        none = await q.find_assets_running(session, org, product="Windows")
    assert searched["operating_system"]["assets"] == 1
    assert running["total"] == 1 and none["total"] == 0 and "warning" in none
    for answer in (searched, running, none):
        assert "assets_named" not in answer


async def test_a_named_asset_is_no_row_of_an_exposure_read() -> None:
    """A name is a lead: the relevance check still reads the call as zero rows, whatever the answer names."""
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        session.add(_asset(org, SERVER))
        await session.commit()
        answer = await q.find_assets_running(session, org, product="ESXi")
    call = CallRows.of(
        FinalizeTurnCall("find_assets_running", {"product": "ESXi"}, q.render(answer, what="Assets running it"))
    )
    assert SERVER in call.names and call.rows == 0
    assert rows_behind_clean_read({"product": "ESXi", "source": "inventory", "result": "none"}, [call]) == []
