# SPDX-License-Identifier: Apache-2.0

"""The asset scope of the findings destinations (#5136, Sam 12 Dec 2026; replaces the #5062 cases-only box).

Three nested levels, each a subset of the one above: ``all`` (every finding the other filters select, with or
without an inventory asset), ``inventory`` (the default: the findings on an inventory asset, case or not),
``cases`` (those of them whose signal joined a case). What a level keeps home is a counted skip, never silent.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services import exposure_destinations as dest
from app.services import exposure_distribution as distribution
from app.services import exposure_findings

#: One inventory asset, as ``_xtm_one_assets`` answers it.
ASSETS = {"asset-1": [{"name": "web-01", "hostname": "web-01", "fqdn": "web-01.example.org"}]}
#: A finding with no asset, one on the inventory asset without a case, one on it with a case.
FINDINGS = [
    {"id": "loose", "source_provider": "github", "external_id": "a", "asset_key": "octo/unknown-repo"},
    {"id": "inv", "source_provider": "defender", "external_id": "b", "asset_key": "m-1", "identity_keys": ["web-01"]},
    {"id": "case", "source_provider": "defender", "external_id": "c", "asset_key": "web-01.example.org"},
]


async def _backed(_db: Any, _org: Any, findings: Any) -> set[str]:
    return {"case"}


def test_the_scope_defaults_to_the_inventory_and_reads_no_former_box() -> None:
    # #5257: ``s5136findscope1`` migrated the #5062 box; it is no longer read.
    assert distribution.finding_scope({}) == "inventory"
    assert distribution.finding_scope(None) == "inventory"
    assert distribution.finding_scope({"finding_cases_only": True}) == "inventory"
    assert distribution.finding_scope({"finding_scope": "ALL"}) == "all"
    assert not hasattr(distribution, "LEGACY_CASES_ONLY_FILTER")
    assert distribution.finding_scope({"finding_scope": "bogus"}) == "inventory"
    assert distribution.cases_only({"finding_scope": "cases"})
    assert not distribution.cases_only({})


def test_the_dialog_saves_one_level_and_refuses_an_unknown_one() -> None:
    assert "finding_scope" not in dest.clean_filters("opencti", {})  # unsaved: the run applies inventory
    assert dest.clean_filters("opencrq", {"finding_scope": "all"})["finding_scope"] == "all"
    assert dest.clean_filters("openaev", {"finding_scope": "cases"})["finding_scope"] == "cases"
    assert "finding_cases_only" not in dest.clean_filters("openaev", {"finding_cases_only": True})
    assert "finding_scope" in dest.filter_keys("opencti") and "finding_cases_only" not in dest.filter_keys("opencti")
    with pytest.raises(dest.DestinationRefusedError):
        dest.clean_filters("opencti", {"finding_scope": "everything"})


@pytest.mark.asyncio
async def test_the_three_levels_are_nested(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exposure_findings, "case_backed", _backed)
    counts = {}
    for scope in ("all", "inventory", "cases"):
        kept, skipped = await distribution.gate_filter(
            object(), "org", list(FINDINGS), {"finding_scope": scope}, assets=ASSETS
        )
        counts[scope] = ([f["id"] for f in kept], skipped)
    assert counts["all"] == (["loose", "inv", "case"], {})
    assert counts["inventory"] == (["inv", "case"], {"not_on_inventory": 1})
    assert counts["cases"] == (["case"], {"not_on_inventory": 1, "not_a_case": 1})
    assert len(counts["all"][0]) >= len(counts["inventory"][0]) >= len(counts["cases"][0])


@pytest.mark.asyncio
async def test_all_and_inventory_never_read_the_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_a: Any, **_k: Any) -> set[str]:
        raise AssertionError("the cases are read only at the cases level")

    monkeypatch.setattr(exposure_findings, "case_backed", never)
    for scope in ("all", "inventory"):
        await distribution.gate_filter(object(), "org", list(FINDINGS), {"finding_scope": scope}, assets=ASSETS)


class _Result:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str]]:
        return self._rows


class _Db:
    """Answers the signals that joined a case, as ``(lower(provider), source_external_id)`` pairs."""

    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self.rows = rows
        self.calls = 0

    async def execute(self, _stmt: Any) -> _Result:
        self.calls += 1
        return _Result(self.rows)


@pytest.mark.asyncio
async def test_a_finding_is_case_backed_by_its_signal_of_the_same_source_and_external_id() -> None:
    db = _Db([("defender", "dev-1|CVE-2026-1"), ("github", "alert-7")])
    findings = [
        {"id": "f1", "source_provider": "Defender", "external_id": "dev-1|CVE-2026-1"},
        {"id": "f2", "source_provider": "defender", "external_id": "dev-2|CVE-2026-1"},
        {"id": "f3", "source_provider": "github", "external_id": "alert-7"},
        {"id": "f4", "source_provider": "github", "external_id": None},
    ]
    assert await exposure_findings.case_backed(db, "org", findings) == {"f1", "f3"}  # type: ignore[arg-type]
    assert db.calls == 1


@pytest.mark.asyncio
async def test_no_finding_with_an_external_id_reads_nothing() -> None:
    db = _Db([])
    assert await exposure_findings.case_backed(db, "org", [{"id": "f", "external_id": ""}]) == set()  # type: ignore[arg-type]
    assert db.calls == 0


def test_the_migration_names_every_findings_sync_scope() -> None:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "s5136findscope1_findings_asset_scope.py"
    spec = importlib.util.spec_from_file_location("s5136findscope1", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.migrated({"findings": True, "finding_cases_only": True}) == {
        "findings": True,
        "finding_scope": "cases",
    }
    assert module.migrated({"push_findings": True}) == {"push_findings": True, "finding_scope": "inventory"}
    assert module.migrated({"finding_scope": "all"}) is None
