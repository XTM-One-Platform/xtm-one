# SPDX-License-Identifier: Apache-2.0

"""#6303: the case read's inventory reads bind exact stored keys and share the list's answer.

On ctem.one a small case took 13 to 165 s to open: ``_read_asset_rows`` and ``_read_running_names``
held a connection 11 to 21 s each, because ``product_filter`` matched ``product_key`` with unanchored
``LIKE`` patterns no index serves (every software row of the organization scanned), and the case read
ran ``for_case`` on its own connection on every open instead of the answer the list reads share (#6250).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.models.organization_asset import OrganizationAssetSoftware
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows, product_keys
from app.services.ctem.assets import version_match as match
from app.services.inventory import software_store

STORED = ("google chrome", "google llc google chrome", "chrome", "chrome remote desktop", "firefox", "chromeos")


def test_covered_keys_take_the_label_behind_or_before_a_word() -> None:
    keys = product_keys.product_keys("Google Chrome")
    covered = inventory_rows.covered_keys(STORED, keys)
    assert set(covered) == {"google chrome", "google llc google chrome", "chrome"}
    assert {"chromeos", "firefox", "chrome remote desktop"}.isdisjoint(covered)
    assert set(inventory_rows.covered_keys(STORED, ("chrome",))) == {
        "chrome",
        "google chrome",
        "google llc google chrome",
        "chrome remote desktop",
    }
    assert inventory_rows.covered_keys(STORED, ()) == ()


def test_the_covered_keys_never_narrow_the_like_patterns() -> None:
    """Every stored key the old ``LIKE`` patterns selected is still selected by the exact list."""
    stored = [*STORED, "mozilla thunderbird (x64 fr)", "thunderbird", "oracle virtualbox 7.2.6", "virtualbox"]
    for label in ("Google Chrome", "Mozilla Thunderbird", "Oracle VirtualBox", "nginx", "Microsoft Windows"):
        keys = product_keys.product_keys(label)
        if not keys:
            continue
        head = keys[0]
        like = {
            k for k in stored if k in keys or k.endswith(" " + head) or k.startswith(head + " ") or f" {head} " in k
        }
        assert like == set(inventory_rows.covered_keys(stored, keys)), label


def test_the_filter_with_stored_keys_is_an_exact_list_never_a_like() -> None:
    column = OrganizationAssetSoftware.product_key
    sql = str(inventory_rows.product_filter(column, ("chrome", "google chrome")).compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "LIKE" not in sql.upper() and "IN" in sql.upper()
    none = str(inventory_rows.product_filter(column, ()).compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "false" in none.lower()


class _Result:
    def all(self) -> list[Any]:
        return []


class _Db:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result()


@pytest.mark.asyncio
async def test_the_inventory_reads_bind_stored_keys_and_skip_an_absent_product(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _stored(_db: Any, _org: Any) -> tuple[str, ...]:
        return STORED

    monkeypatch.setattr(software_store, "stored_product_keys", _stored)
    db = _Db()
    org = uuid.uuid4()
    await inventory_rows.read_asset_rows(db, org, ("chrome",), None)  # type: ignore[arg-type]
    await versions._read_running_names(db, org, ("chrome",))  # type: ignore[arg-type]
    await inventory_rows.read_platforms(db, org, ("chrome",))  # type: ignore[arg-type]
    await inventory_rows.read_rows(db, org, ("chrome",))  # type: ignore[arg-type]
    for statement in db.statements:
        sql = str(statement.compile(dialect=postgresql.dialect())).upper()  # type: ignore[no-untyped-call]
        assert "LIKE" not in sql, sql
    # A product no asset runs reads nothing at all.
    absent = _Db()
    assert await inventory_rows.read_asset_rows(absent, org, ("winrar",), None) == []  # type: ignore[arg-type]
    assert await versions._read_running_names(absent, org, ("winrar",)) == []  # type: ignore[arg-type]
    assert await inventory_rows.read_platforms(absent, org, ("winrar",)) == {}  # type: ignore[arg-type]
    assert absent.statements == []


class _Own:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.fixture
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(match, "_open_session", _Own)
    monkeypatch.setattr(match, "_read_memo", {})
    monkeypatch.setattr(match, "_reads_in_flight", {})
    monkeypatch.setattr(match, "_read_slots", None)


def _case() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind="upgrade",
        product_label="Google Chrome",
        fixed_version="150.0",
        fixed_versions=None,
        title="t",
        updated_at=datetime(2026, 12, 20, 7, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean")
async def test_concurrent_case_reads_and_the_list_share_one_inventory_read(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    answer = {"versions": [{"version": "149.0", "asset_count": 2, "sources": ["intune"]}]}

    async def for_case(db: Any, case: Any, **_kw: Any) -> dict[str, Any]:
        calls.append(case.id)
        assert not isinstance(db, _Db)  # a session of its own
        await asyncio.sleep(0.01)
        return answer

    monkeypatch.setattr(versions, "for_case", for_case)
    case = _case()
    got = await asyncio.gather(*(match.shared_for_case(case) for _ in range(5)))
    assert len(calls) == 1 and all(g == answer for g in got)
    # A copy: the caller changes it, the kept answer stays.
    got[0]["versions"].append({"version": "x"})
    again = await match.shared_for_case(case)
    assert again == answer and len(calls) == 1
    # A new version of the case is read again.
    case.updated_at = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
    await match.shared_for_case(case)
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean")
async def test_a_failed_case_inventory_read_raises_and_is_never_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    async def broken(_db: Any, case: Any, **_kw: Any) -> dict[str, Any]:
        calls.append(case.id)
        raise RuntimeError("statement timeout")

    monkeypatch.setattr(versions, "for_case", broken)
    case = _case()
    with pytest.raises(RuntimeError):
        await match.shared_for_case(case)
    with pytest.raises(RuntimeError):
        await match.shared_for_case(case)
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean")
async def test_no_inventory_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(_db: Any, _case: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(versions, "for_case", none)
    assert await match.shared_for_case(_case()) is None
