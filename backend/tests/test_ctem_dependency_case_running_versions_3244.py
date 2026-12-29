# SPDX-License-Identifier: Apache-2.0

"""A repository dependency case reads its running versions (#3244).

An upgrade case opened from a repository dependency finding (trigger path ``code_flaw``:
the OpenCTI purl match, GitLab, Dependabot) is a language package case: its repository's
package rows are running versions, and the case's own signals' ``installed_version`` is the
fallback when the inventory answers nothing. A server or OS case keeps the #2223 rule.
"""

from __future__ import annotations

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


def _sql(*conditions: object) -> str:
    statement = select(OrganizationAssetSoftware.id).where(*conditions)  # type: ignore[arg-type]
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]


def test_a_dependency_signal_admits_the_repository_package_rows() -> None:
    sql = _sql(*inventory_rows.package_case_rows(OrganizationAssetSoftware, uuid.uuid4()))
    assert "language_package" in sql
    assert "trigger_path = 'code_flaw'" in sql
    assert "evidence ->> 'purl'" in sql and "pkg:npm/%" in sql
    assert "EXISTS" in sql


def test_a_case_without_a_signal_still_reads_no_package_rule() -> None:
    assert inventory_rows.package_case_rows(OrganizationAssetSoftware, None) == []


def _evidence(version: str, repository: str = "acme/web") -> dict[str, Any]:
    return {
        "event": "opencti_dependency_vulnerability",
        "affected_package": "@graphql-tools/utils",
        "installed_version": version,
        "purl": f"pkg:npm/%40graphql-tools/utils@{version}",
        "repository": repository,
        "assets": [repository],
    }


def test_the_signal_installed_version_is_the_running_version() -> None:
    answer = versions.signal_running_versions(
        [_evidence("10.11.0")], product_label="@graphql-tools/utils", fixed_version="10.11.1"
    )
    assert answer is not None
    assert answer["version_source"] == "signal"
    assert [v["version"] for v in answer["versions"]] == ["10.11.0"]
    assert answer["versions"][0]["sources"] == ["signal"]
    assert answer["assets_below_fixed"] == 1
    match = version_match.version_match(answer, product_label="@graphql-tools/utils", fixed_version="10.11.1")
    assert match["running"].startswith("10.11.0 on 1 asset(s)")


def test_two_versions_on_one_repository_are_both_listed() -> None:
    answer = versions.signal_running_versions(
        [_evidence("10.11.0"), _evidence("12.0.1")], product_label="@graphql-tools/utils", fixed_version="10.11.1"
    )
    assert answer is not None
    assert sorted(v["version"] for v in answer["versions"]) == ["10.11.0", "12.0.1"]
    assert answer["asset_count"] == 1


@pytest.mark.parametrize("version", ["", "unknown"])
def test_a_signal_without_a_version_reports_nothing(version: str) -> None:
    evidence = _evidence("x") | {"installed_version": version}
    assert versions.signal_running_versions([evidence], product_label="pkg", fixed_version="1.0") is None


class _Db:
    """A session whose savepoint opens and whose read answers the given signal evidences."""

    def __init__(self, evidences: list[dict[str, Any]]) -> None:
        self._evidences = evidences

    def begin_nested(self) -> Any:
        class _Savepoint:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *exc: object) -> bool:
                return False

        return _Savepoint()

    async def execute(self, _statement: object) -> Any:
        return SimpleNamespace(all=lambda: [(e,) for e in self._evidences])


def _case() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind="upgrade",
        product_label="@graphql-tools/utils",
        fixed_version="10.11.1",
        fixed_versions=None,
    )


@pytest.mark.asyncio
async def test_the_card_falls_back_on_the_signal_when_no_asset_reports_the_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_inventory(_db: object, _case: object, **_: object) -> None:
        return None

    monkeypatch.setattr(versions, "for_case", no_inventory)
    match = await version_match.match_for_case(_Db([_evidence("10.11.0")]), _case())  # type: ignore[arg-type]
    assert match is not None
    assert match["running"].startswith("10.11.0")
    assert "no asset reports" not in match["running"]


@pytest.mark.asyncio
async def test_the_inventory_answer_wins_over_the_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    inventory = versions.running_versions(
        [
            {"vendor": "", "product": "@graphql-tools/utils", "version": v, "asset_ids": ["a1"], "sources": ["sbom"]}
            for v in ("10.11.0", "12.0.1")
        ],
        product_label="@graphql-tools/utils",
        fixed_version="10.11.1",
    )

    async def from_inventory(_db: object, _case: object, **_: object) -> Any:
        return inventory

    monkeypatch.setattr(versions, "for_case", from_inventory)
    match = await version_match.match_for_case(_Db([_evidence("9.0.0")]), _case())  # type: ignore[arg-type]
    assert match is not None
    assert "9.0.0" not in match["running"]
    assert "10.11.0" in match["running"] and "12.0.1" in match["running"]


@pytest.mark.asyncio
async def test_no_signal_version_keeps_the_running_side_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_inventory(_db: object, _case: object, **_: object) -> None:
        return None

    monkeypatch.setattr(versions, "for_case", no_inventory)
    match = await version_match.match_for_case(_Db([]), _case())  # type: ignore[arg-type]
    assert match is not None
    assert match["running"].startswith("unknown: no asset reports")
    assert match["blind"] is True
