# SPDX-License-Identifier: Apache-2.0

"""#7309 on PostgreSQL: a failed optional read costs the posture its own data, never the page.

The inventory read of the Exposed layer ran into the statement timeout. The collector swallowed the error and left
the transaction aborted: no product credentials, no snapshot, then a 500 on the user row its rollback had expired.
The read itself joined every installation to its asset's whole JSON record; it now probes each product once.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy import exc as sa_exc

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import ctem_metrics
from app.core.db_availability import recover_failed_read
from app.models.ctem_posture_snapshot import CtemPostureSnapshot
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.models.platform_registration import PlatformRegistration
from app.models.user import User
from app.services.asset_reachability import REACHABILITY_FIELDS, asset_reachability
from app.services.ctem.cases import stack_matcher
from app.services.ctem.core import product_credentials
from app.services.ctem.reporting import metrics_collector as collector
from app.services.inventory import exposed_products, software_store
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

_STACK = [{"label": "Google Chrome", "product": "Chrome", "vendor": "Google", "cpe": ""}]
_ROWS: tuple[list[Any], list[Any]] = ([{"name": "ws-1", "category": "host"}], [])


@pytest.fixture(autouse=True)
def _alone() -> Iterator[None]:
    software_store.invalidate_matcher_cache()
    yield
    software_store.invalidate_matcher_cache()


@asynccontextmanager
async def _database() -> AsyncIterator[ScratchDatabase]:
    async with scratch_database("ctemposture7309", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db


async def _timed_out(session: Any) -> None:
    """A statement cancelled by its timeout, outside any savepoint, as in production."""
    await session.execute(text("SET LOCAL statement_timeout = 50"))
    await session.execute(text("SELECT pg_sleep(5)"))


async def _user(session: Any) -> User:
    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@test.local", full_name="Alice", hashed_password="x")
    session.add(user)
    await session.commit()
    return user


def _wire(monkeypatch: pytest.MonkeyPatch, **reads: Any) -> list[str]:
    """The DB phase of the collector with the *reads* given; the providers whose credentials were asked."""
    asked: list[str] = []

    async def stack(_db: Any) -> list[dict[str, Any]]:
        return _STACK

    async def rows(_db: Any) -> Any:
        return _ROWS

    async def scope(_db: Any, _stack: Any) -> None:
        return None

    async def creds(db: Any, _user_id: str, provider: str) -> None:
        # The statement the aborted transaction used to refuse.
        await db.execute(select(func.count()).select_from(User))
        asked.append(provider)

    monkeypatch.setattr(stack_matcher, "organization_software", stack)
    monkeypatch.setattr(collector, "_profile_asset_rows", rows)
    monkeypatch.setattr(collector, "_funnel_scope", scope)
    monkeypatch.setattr(product_credentials, "user_creds", creds)
    for name, read in reads.items():
        monkeypatch.setattr(exposed_products, name, read)
    return asked


async def test_the_posture_answers_when_the_inventory_read_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(db: Any, *_args: Any) -> list[str]:
        await _timed_out(db)
        return []

    async with _database() as db, db.sessions() as session:
        session.add(Organization(id=uuid.uuid4(), name="Fake estate", role="primary"))
        user = await _user(session)
        asked = _wire(monkeypatch, exposed_labels=slow)
        payload, _facts = await ctem_metrics._build_posture_payload(session, user, "cyber")
        assert asked == ["opencti", "openaev"]
        assert payload["stages"]
        # Today's snapshot is stored: the transaction was usable again.
        assert len(payload["trend"]) == 1
        assert user.full_name == "Alice"
        assert (await session.execute(select(func.count()).select_from(CtemPostureSnapshot))).scalar_one() == 1


async def test_the_posture_answers_when_its_snapshot_cannot_be_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rollback of the snapshot keeps the user and the registrations the payload still reads."""
    async with _database() as db, db.sessions() as session:
        user = await _user(session)
        session.add(
            PlatformRegistration(
                platform_identifier="opencti",
                platform_title="OpenCTI",
                platform_url="https://opencti.test.local",
                platform_id=uuid.uuid4().hex,
                platform_version="1.0",
                status="active",
            )
        )
        await session.commit()
        await session.execute(
            text("ALTER TABLE ctem_posture_snapshots ADD CONSTRAINT refuse_all CHECK (vertical <> 'cyber')")
        )
        await session.commit()
        _wire(monkeypatch)
        payload, _facts = await ctem_metrics._build_posture_payload(session, user, "cyber")
        assert payload["trend"] == []
        assert payload["products"]["opencti"]["url"] == "https://opencti.test.local"
        assert user.full_name == "Alice"


async def test_no_connection_is_held_while_the_products_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    held: list[bool] = []

    async with _database() as db, db.sessions() as session:
        _wire(monkeypatch, exposed_labels=_no_label)
        original = collector._attach_funnel

        def attach(*args: Any) -> None:
            held.append(session.in_transaction())
            original(*args)

        monkeypatch.setattr(collector, "_attach_funnel", attach)
        await collector.build_posture_for_user(session, str(uuid.uuid4()), "cyber")
    assert held == [False]


async def _no_label(*_args: Any) -> list[str]:
    return []


async def test_a_failed_read_never_drops_the_work_of_the_caller() -> None:
    async with _database() as db, db.sessions() as session:
        user = await _user(session)
        # A read alone: the session is usable again and the loaded row keeps its values.
        with pytest.raises(sa_exc.DBAPIError) as caught:
            await _timed_out(session)
        assert await recover_failed_read(session, caught.value) is True
        assert user.full_name == "Alice"
        assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
        # An error no database answered changes nothing.
        assert await recover_failed_read(session, ValueError("a bad profile")) is False
        # An unsaved change, or the savepoint of the caller, is the caller's to settle.
        user.full_name = "Bob"
        assert await recover_failed_read(session, caught.value) is False
        assert user.full_name == "Bob"
        await session.commit()
        async with session.begin_nested():
            assert await recover_failed_read(session, caught.value) is False


# ── The read itself ──────────────────────────────────────────────────────────


def _asset(org: uuid.UUID, name: str, **fields: str) -> OrganizationAsset:
    return OrganizationAsset(
        id=uuid.uuid4(),
        organization_id=org,
        canonical_key=name,
        name=name,
        name_key=name,
        fields={key: {"value": value, "source": "edr"} for key, value in fields.items()},
    )


def _installed(asset: OrganizationAsset, vendor: str, product: str, version: str = "1.0") -> OrganizationAssetSoftware:
    return OrganizationAssetSoftware(
        organization_id=asset.organization_id,
        asset_id=asset.id,
        vendor=vendor,
        vendor_key=software_store._key(vendor),
        product=product,
        product_key=software_store._key(product),
        version=version,
        sources=["edr"],
    )


async def _joined(session: Any, org: uuid.UUID, labels: list[str], groups: list[Any]) -> list[str]:
    """What the join over every installation answered before #7309: the reference."""
    inst, asset = OrganizationAssetSoftware, OrganizationAsset
    rows = await session.execute(
        select(inst.vendor, inst.product, asset.name, asset.fields)
        .join(asset, asset.id == inst.asset_id)
        .where(inst.organization_id == org)
    )
    by_label = {label.lower(): label for label in labels}
    return sorted(
        {
            by_label[name]
            for vendor, product, asset_name, fields in rows.all()
            if (name := software_store.display_name(vendor, product).lower()) in by_label
            and not exposed_products.proven_unreachable(asset_name, fields, groups)
        }
    )


async def test_the_labels_are_the_ones_the_join_over_every_installation_answered() -> None:
    groups = [{"name": "DMZ", "internet_facing": "yes"}]
    labels = [
        "Google Chrome",
        "Oracle Java",
        "Contoso Agent",
        "Fabrikam Agent",
        "Internal DB",
        "Edge Proxy",
        "Unseen Tool",
        "Laptop Tool",
        "7-Zip",
    ]
    async with _database() as db, db.sessions() as session:
        org, other = uuid.uuid4(), uuid.uuid4()
        session.add_all(
            [
                Organization(id=org, name="Fake estate", role="primary"),
                Organization(id=other, name="Another estate", role="tracked", relationship="customer"),
            ]
        )
        await session.flush()
        laptop = _asset(org, "laptop", category="host", subcategory="laptop", internet_facing="no")
        server = _asset(org, "server", category="host", subcategory="server", internet_facing="No")
        fronted = _asset(org, "fronted", category="host", internet_facing="no", group="DMZ")
        unknown = _asset(org, "unknown", category="host", subcategory="server")
        # A record whose value is not wrapped, as an older row holds it.
        raw = _asset(org, "raw", category="host")
        raw.fields = {"category": "host", "internet_facing": "no"}
        foreign = _asset(other, "foreign", category="host", subcategory="laptop")
        session.add_all([laptop, server, fronted, unknown, raw, foreign])
        await session.flush()
        session.add_all(
            [
                # The product already names its vendor, whatever the publisher's spelling.
                _installed(laptop, "Google LLC", "Google Chrome", "2.0"),
                _installed(server, "Google LLC", "Google Chrome", "1.0"),
                _installed(unknown, "Oracle", "Java"),
                # One product of three vendors: the first installation by version is not the label's.
                _installed(unknown, "Adatum", "Agent", "0.1"),
                _installed(unknown, "Contoso", "Agent", "5.0"),
                _installed(laptop, "Fabrikam", "Agent", "9.0"),
                # Only on assets proven unreachable.
                _installed(server, "Internal", "DB"),
                _installed(raw, "Internal", "DB"),
                _installed(fronted, "Edge", "Proxy"),
                _installed(laptop, "", "7-Zip"),
                _installed(laptop, "Laptop", "Tool"),
                # Another organization's installation is not this one's.
                _installed(foreign, "Unseen", "Tool"),
            ]
        )
        await session.commit()
        answer = await exposed_products.exposed_labels(session, org, labels, groups)
        assert answer == await _joined(session, org, labels, groups)
        assert answer == sorted(set(labels) - {"Internal DB", "Unseen Tool"})
        # Without the group that faces the internet, its asset is unreachable too.
        assert "Edge Proxy" not in await exposed_products.exposed_labels(session, org, labels, [])
        assert await exposed_products.exposed_labels(session, org, [], groups) == []


async def test_the_read_does_not_follow_the_number_of_installations() -> None:
    """One product on many assets: one probe, and no asset record travels."""
    statements: list[str] = []
    async with _database() as db, db.sessions() as session:
        org = uuid.uuid4()
        session.add(Organization(id=org, name="Fake estate", role="primary"))
        await session.flush()
        assets = [_asset(org, f"ws-{n}", category="host", subcategory="workstation") for n in range(300)]
        session.add_all(assets)
        await session.flush()
        session.add_all([_installed(asset, "Google", "Chrome", f"{n}.0") for n, asset in enumerate(assets)])
        await session.commit()
        fetched: list[int] = []

        def count(_conn: Any, cursor: Any, statement: str, *_rest: Any) -> None:
            statements.append(statement)
            fetched.append(cursor.rowcount)

        event.listen(db.engine.sync_engine, "after_cursor_execute", count)
        try:
            assert await exposed_products.exposed_labels(session, org, ["Google Chrome"], []) == ["Google Chrome"]
        finally:
            event.remove(db.engine.sync_engine, "after_cursor_execute", count)
    assert len(statements) == 2
    assert fetched == [0, 1]
    # The record is unpacked in one place, never selected.
    assert all("organization_assets.fields," not in s and "organization_assets.fields \n" not in s for s in statements)


def test_the_rule_reads_no_field_the_query_leaves_out() -> None:
    class Seen(dict[str, Any]):
        asked: set[str] = set()

        def get(self, key: str, default: Any = None) -> Any:
            self.asked.add(key)
            return super().get(key, default)

    for fields in ({}, {"category": "host"}, {"internet_facing": "no", "group": "DMZ"}):
        asset_reachability(Seen(fields), [])
    assert Seen.asked <= set(REACHABILITY_FIELDS)


def test_the_product_of_a_label_is_the_label_or_its_last_words() -> None:
    assert exposed_products.product_keys_of(["Google  Chrome", " "]) == {
        "google chrome": {"google  chrome"},
        "chrome": {"google  chrome"},
    }
