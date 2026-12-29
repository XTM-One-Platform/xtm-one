# SPDX-License-Identifier: Apache-2.0

"""#4152: a view build that reads an unchanged primary asset index matches its members from the last one."""

from __future__ import annotations

import uuid

import pytest

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases_source as source

WORKSTATIONS = "Employee workstations (laptops and desktops)"
NAMES = {pa.primary_asset_key(WORKSTATIONS): WORKSTATIONS}
ORG = uuid.UUID("00000000-0000-4000-8000-000000004152")


def _index(source_kind: str = "manual", os_family: str = "Windows") -> pa.PrimaryAssetIndex:
    link = pa.Link(pa.primary_asset_key(WORKSTATIONS), source_kind, ("used_by",))
    reacher = pa.Reacher(
        name="LAPTOP-042", keys={"laptop-042"}, products={"windows 11": "Microsoft Windows 11"}, os_family=os_family
    )
    reacher.links.append((link, "asset_group", "All Windows x86_64"))
    return pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])


def _octi(vuln: str = "v1") -> SourceIssue:
    return SourceIssue(source="opencti", external_id=vuln, name="CVE-2026-1", cve="CVE-2026-1", product="Windows")


@pytest.fixture(autouse=True)
def _fresh_settled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "_settled_indexes", {})


def test_two_reads_of_the_same_links_have_one_fingerprint() -> None:
    assert _index().fingerprint() == _index().fingerprint()


def test_a_changed_link_source_or_device_changes_the_fingerprint() -> None:
    assert _index("manual").fingerprint() != _index("rule").fingerprint()
    assert _index(os_family="Windows").fingerprint() != _index(os_family="Linux").fingerprint()


def test_an_unchanged_index_answers_from_the_last_matching(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    real = pa.member_primary_assets

    def counted(
        index: pa.PrimaryAssetIndex, names: dict[str, str], *, software: list[str], keys: list[str]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        calls.append(tuple(software))
        return real(index, names, software=software, keys=list(keys))

    monkeypatch.setattr(pa, "member_primary_assets", counted)
    first = source._with_settled_primary_assets(ORG, [_octi("v1")], _index(), NAMES)
    second = source._with_settled_primary_assets(ORG, [_octi("v2")], _index(), NAMES)
    assert calls == [("Windows",)]
    assert first[0].primary_assets == second[0].primary_assets == (WORKSTATIONS,)


def test_a_changed_index_is_matched_again() -> None:
    first = source._with_settled_primary_assets(ORG, [_octi()], _index("manual"), NAMES)
    second = source._with_settled_primary_assets(ORG, [_octi()], _index("rule"), NAMES)
    assert first[0].inferred_primary_assets == ()
    assert second[0].inferred_primary_assets == (WORKSTATIONS,)


def test_changed_profile_names_are_matched_again() -> None:
    first = source._with_settled_primary_assets(ORG, [_octi()], _index(), NAMES)
    second = source._with_settled_primary_assets(ORG, [_octi()], _index(), {})
    assert first[0].primary_assets == (WORKSTATIONS,)
    assert second[0].primary_assets == (pa.primary_asset_key(WORKSTATIONS),)


def test_without_an_organization_nothing_is_kept() -> None:
    source._with_settled_primary_assets(None, [_octi()], _index(), NAMES)
    assert source._settled_indexes == {}
