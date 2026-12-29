# SPDX-License-Identifier: Apache-2.0

"""A package case counts only its own ecosystem and its own repositories (#3891).

An npm ``tar`` case must never count the Rust crate ``tar`` (``pkg:cargo/tar``), and a
Dependabot case on one repository must never count the other repositories running the same
package in its totals: they are reported apart as ``same_product_elsewhere``.
"""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.models.organization_asset import OrganizationAssetSoftware
from app.services import ctem_case_versions as versions
from app.services import ctem_version_match as version_match
from app.services.ctem.assets import inventory_rows

# repo-a, repo-b: npm tar 7.5.24; repo-c, repo-d: the Rust crate tar 0.4.46.
_INVENTORY = [
    ("", "tar", "7.5.24", "", "tar", ["id-a", "id-b"], "pkg:npm/tar@7.5.24"),
    ("", "tar", "0.4.46", "", "tar", ["id-c", "id-d"], "pkg:cargo/tar@0.4.46"),
]
_IDS = {"acme/repo-a": "id-a", "acme/repo-b": "id-b", "acme/repo-c": "id-c", "acme/repo-d": "id-d"}


def _dependabot(repository: str, ecosystem: str = "npm") -> dict[str, Any]:
    return {
        "event": "dependabot_alert",
        "affected_package": "tar",
        "ecosystem": ecosystem,
        "fixed_version": "8.0.2",
        "repository": repository,
    }


class _Db:
    """A session whose savepoint opens and whose one read answers the case's signal evidences."""

    def __init__(self, evidences: list[dict[str, Any]]) -> None:
        self._evidences = evidences

    def begin_nested(self) -> Any:
        return contextlib.AsyncExitStack()

    async def execute(self, _statement: object) -> Any:
        return SimpleNamespace(all=lambda: [(e,) for e in self._evidences])


def _case() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind="upgrade",
        product_label="tar",
        fixed_version="8.0.2",
        fixed_versions=None,
        validations=None,
    )


@pytest.fixture
def inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    """The inventory reads: the ecosystem rule applied on the purl, the scope by asset name."""

    async def rows(_db: Any, _org: Any, _keys: Any, _family: Any = None, _case: Any = None, **kw: Any) -> Any:
        kinds = kw.get("ecosystems") or frozenset()
        kept = [r[:6] for r in _INVENTORY if not kinds or r[6].split(":", 1)[1].split("/", 1)[0] in kinds]
        return kept, {(r[0], r[1], r[2]): {"github"} for r in kept}

    async def platforms(*_a: Any) -> dict[str, str | None]:
        return {}

    async def scope(_db: Any, _org: Any, names: list[str]) -> set[str]:
        return {_IDS[n] for n in names if n in _IDS}

    monkeypatch.setattr(inventory_rows, "read_rows", rows)
    monkeypatch.setattr(inventory_rows, "read_platforms", platforms)
    monkeypatch.setattr(versions, "_read_scope_ids", scope)


def test_the_signals_name_the_ecosystem_and_the_repositories() -> None:
    assert versions.package_case_scope([_dependabot("acme/repo-a")]) == (frozenset({"npm"}), ["acme/repo-a"])
    purl = {"affected_package": "tar", "purl": "pkg:cargo/tar@0.4.46", "repository": "acme/repo-c"}
    assert versions.package_case_scope([purl]) == (frozenset({"cargo"}), ["acme/repo-c"])
    assert versions.package_case_scope([_dependabot("acme/repo-c", "rust")])[0] == frozenset({"cargo"})
    assert versions.package_case_scope([{"cve": "CVE-2026-1"}]) == (frozenset(), None)


def test_the_ecosystem_rule_keeps_only_the_case_ecosystem_purls() -> None:
    soft = OrganizationAssetSoftware
    sql = str(
        select(soft.id)
        .where(*inventory_rows.ecosystem_rows(soft, frozenset({"npm"})))
        .compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})  # type: ignore[no-untyped-call]
    )
    assert "pkg:npm/%" in sql and "pkg:cargo/%" in sql  # a cargo row is a language row, kept only as npm
    assert inventory_rows.ecosystem_rows(soft, frozenset()) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("inventory")
async def test_an_npm_case_on_one_repository_counts_one_asset() -> None:
    """The issue's acceptance test: npm ``tar`` on repo A, fixed 8.0.2."""
    running = await versions.for_case(_Db([_dependabot("acme/repo-a")]), _case())  # type: ignore[arg-type]
    assert running is not None
    assert running["assets_below_fixed"] == 1
    assert running["asset_count"] == 1
    assert [v["version"] for v in running["versions"]] == ["7.5.24"]
    assert running["ecosystems"] == ["npm"]
    assert running["same_product_elsewhere"] == {"asset_count": 1, "asset_ids": ["id-b"]}
    match = await version_match.match_for_case(_Db([_dependabot("acme/repo-a")]), _case())  # type: ignore[arg-type]
    assert match is not None and match["assets_below_fixed"] == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("inventory")
async def test_a_cargo_case_counts_only_the_crate() -> None:
    signals = [_dependabot("acme/repo-c", "rust"), _dependabot("acme/repo-d", "rust")]
    running = await versions.for_case(_Db(signals), _case())  # type: ignore[arg-type]
    assert running is not None
    assert [v["version"] for v in running["versions"]] == ["0.4.46"]
    assert running["asset_count"] == 2
    assert "same_product_elsewhere" not in running


@pytest.mark.asyncio
@pytest.mark.usefixtures("inventory")
async def test_a_case_with_no_package_signal_reads_as_before() -> None:
    running = await versions.for_case(_Db([{"cve": "CVE-2026-1"}]), _case())  # type: ignore[arg-type]
    assert running is not None
    assert running["asset_count"] == 4
    assert "ecosystems" not in running and "same_product_elsewhere" not in running


def test_rows_outside_the_scope_are_reported_apart() -> None:
    rows = [{"vendor": "", "product": "tar", "version": "1", "asset_ids": ["x", "y"]}]
    kept, elsewhere = versions.scoped_rows(rows, {"x"}, product_label="tar")
    assert [r["asset_ids"] for r in kept] == [["x"]]
    assert elsewhere == {"asset_count": 1, "asset_ids": ["y"]}
    assert versions.scoped_rows(rows, None, product_label="tar") == (rows, None)
    assert versions.scoped_rows(rows, set(), product_label="tar") == (rows, None)
