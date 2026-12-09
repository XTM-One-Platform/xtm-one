# SPDX-License-Identifier: Apache-2.0

"""#3910: same-name language packages of two ecosystems are two software, never one record.

``tar`` of npm and ``tar`` of cargo were folded into one software whose versions mixed both
ecosystems and whose purl was the first one read; ``uuid`` 1.0.0 of npm and of cargo collapsed
into one version row. The pure half (rows, edges, types, the legacy split, the reference parse).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

from app.services import organization_inventory_query as query
from app.services import organization_software_store as sw


def _inst(purl: str, version: str, product: str = "tar") -> dict[str, Any]:
    return {"vendor": "", "product": product, "version": version, "purl": purl, "sources": ["sbom"]}


def test_npm_and_cargo_tar_are_two_software_each_with_its_own_purl_and_versions() -> None:
    rows = sw.software_rows(
        [
            _inst("pkg:npm/tar@7.5.24", "7.5.24"),
            _inst("pkg:npm/tar@7.5.24", "7.5.24"),
            _inst("pkg:cargo/tar@0.4.46", "0.4.46"),
        ]
    )
    assert set(rows) == {("", "tar", "npm"), ("", "tar", "cargo")}
    npm, cargo = rows[("", "tar", "npm")], rows[("", "tar", "cargo")]
    assert (npm.ecosystem, npm.purl, set(npm.versions)) == ("npm", "pkg:npm/tar", {"7.5.24"})
    assert (cargo.ecosystem, cargo.purl, set(cargo.versions)) == ("cargo", "pkg:cargo/tar", {"0.4.46"})


def test_one_version_string_in_two_ecosystems_is_two_version_rows_with_their_own_purl() -> None:
    rows = sw.software_rows(
        [_inst("pkg:npm/uuid@1.0.0", "1.0.0", "uuid"), _inst("pkg:cargo/uuid@1.0.0", "1.0.0", "uuid")]
    )
    assert rows[("", "uuid", "npm")].versions["1.0.0"]["purl"] == "pkg:npm/uuid@1.0.0"
    assert rows[("", "uuid", "cargo")].versions["1.0.0"]["purl"] == "pkg:cargo/uuid@1.0.0"


def test_software_with_no_package_purl_keeps_an_empty_ecosystem() -> None:
    rows = sw.software_rows(
        [
            {"vendor": "Google", "product": "Chrome", "version": "131.0"},
            {"vendor": "", "product": "openssl", "version": "3.0", "purl": "pkg:deb/debian/openssl@3.0"},
        ]
    )
    assert set(rows) == {("google", "chrome", ""), ("", "openssl", "")}


def test_dependency_edges_land_on_the_package_of_their_ecosystem() -> None:
    edges = sw.dependency_edges(
        [
            {"product": "app", "version": "1", "purl": "pkg:npm/app@1", "depends_on": ["tar 7.5.24"]},
            {"product": "tar", "version": "7.5.24", "purl": "pkg:npm/tar@7.5.24"},
        ]
    )
    assert edges == [(("", "app", "npm", "1"), ("", "tar", "npm", "7.5.24"), "depends_on")]


def test_types_are_keyed_by_ecosystem() -> None:
    types = sw.software_types([{"product": "tar", "purl": "pkg:cargo/tar@0.4.46", "type": "library"}])
    assert types == {("", "tar", "cargo"): "library"}


def _record(purl: str, origin: str = "synced", ecosystem: str = "") -> Any:
    return SimpleNamespace(purl=purl, origin=origin, ecosystem=ecosystem)


def test_a_mixed_legacy_record_keeps_its_id_for_the_ecosystem_of_its_own_purl() -> None:
    legacy = _record("pkg:cargo/tar")
    stored = {("", "tar", ""): legacy}
    rows = sw.software_rows([_inst("pkg:npm/tar@7.5.24", "7.5.24"), _inst("pkg:cargo/tar@0.4.46", "0.4.46")])
    sw._adopt_legacy_records(cast(Any, stored), rows)
    assert stored == {("", "tar", "cargo"): legacy}
    assert legacy.ecosystem == "cargo"


def test_a_hand_typed_or_still_reported_record_never_moves() -> None:
    manual = _record("pkg:npm/tar", origin="manual")
    stored = {("", "tar", ""): manual}
    sw._adopt_legacy_records(cast(Any, stored), sw.software_rows([_inst("pkg:npm/tar@1", "1")]))
    assert stored == {("", "tar", ""): manual}
    plain = _record("")
    stored = {("", "zlib", ""): plain}
    sw._adopt_legacy_records(cast(Any, stored), sw.software_rows([{"product": "zlib", "version": "1"}]))
    assert stored == {("", "zlib", ""): plain}


def test_a_reference_names_an_ecosystem_by_prefix_or_purl() -> None:
    assert query._software_ref("npm:tar") == ("tar", "npm")
    assert query._software_ref("pkg:cargo/tar@0.4.46") == ("tar", "cargo")
    assert query._software_ref("tar") == ("tar", None)
    # A colon that names no ecosystem is part of the name.
    assert query._software_ref("Microsoft: Teams") == ("Microsoft: Teams", None)


async def test_a_bare_name_two_ecosystems_carry_answers_both_candidates() -> None:
    npm, cargo = uuid.uuid4(), uuid.uuid4()

    class _Rows:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def all(self) -> list[tuple[Any, ...]]:
            return self._rows

    class _Db:
        async def execute(self, _stmt: Any) -> _Rows:
            return _Rows([(cargo, "tar", "cargo", "pkg:cargo/tar"), (npm, "tar", "npm", "pkg:npm/tar")])

    answer = await query.get_software(cast(Any, _Db()), uuid.uuid4(), "tar")
    assert answer is not None and answer["ambiguous"] is True
    assert [(c["ecosystem"], c["id"]) for c in answer["candidates"]] == [("cargo", str(cargo)), ("npm", str(npm))]


def test_the_matcher_reads_one_product_across_its_ecosystems() -> None:
    """matcher_entries is unchanged: one entry per vendor and product (the merge lives in matcher_software)."""
    entries = sw.matcher_entries(
        [{"vendor": "", "product": "tar", "cpe": "", "purl": "", "versions": ["7.5.24", "0.4.46"]}]
    )
    assert [(e["product"], e["versions"]) for e in entries] == [("tar", ["0.4.46", "7.5.24"])]
