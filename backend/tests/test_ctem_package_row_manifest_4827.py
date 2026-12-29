# SPDX-License-Identifier: Apache-2.0

"""#4827: a repository package row names its own manifest; inventory versions clear "not reported".

A package declared at 46.0.7 in manifest A and 51.0.1 in manifest B gives two rows, each naming its
own manifest; an advisory range on A never attributes 51.0.1 to A. A row synced before the change
names none: the advisory manifests are served marked inferred. A parsed running version the
inventory reads clears "no running version reported"; "not known" stays.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.integrations.providers.github.code_host import github_manifest_index, github_sbom_software
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import version_match as match
from app.services.ctem.assets import version_missing
from app.services.inventory import asset_identity as identity
from app.services.inventory import asset_store as store

A = "services/api/poetry.lock"
B = "services/worker/poetry.lock"

EVIDENCES: list[dict[str, Any]] = [
    {
        "affected_package": "cryptography",
        "vulnerable_range": ">= 42.0.0, < 46.0.8",
        "fixed_version": "46.0.8",
        "manifest_path": A,
        "scope": "runtime",
        "advisory": "GHSA-aaaa-bbbb-cccc",
    }
]


def _row(version: str, *manifests: str) -> dict[str, Any]:
    return {
        "vendor": "",
        "product": "cryptography",
        "version": version,
        "asset_ids": ["repo-1"],
        "sources": ["github"],
        **({"manifests": list(manifests)} if manifests else {}),
    }


def _by_version(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["version"]: row for row in answer["versions"]}


def _sbom(*packages: tuple[str, str]) -> dict[str, Any]:
    return {
        "sbom": {
            "spdxVersion": "SPDX-2.3",
            "SPDXID": "SPDXRef-DOCUMENT",
            "name": "acme/mono",
            "packages": [
                {
                    "name": name,
                    "SPDXID": f"SPDXRef-pypi-{name}-{version}",
                    "versionInfo": version,
                    "externalRefs": [
                        {
                            "referenceCategory": "PACKAGE-MANAGER",
                            "referenceType": "purl",
                            "referenceLocator": f"pkg:pypi/{name}@{version}",
                        }
                    ],
                }
                for name, version in packages
            ],
            "relationships": [],
        }
    }


def _manifest(path: str, *deps: tuple[str, str]) -> dict[str, Any]:
    return {"filename": path, "dependencies": {"nodes": [{"packageName": n, "requirements": r} for n, r in deps]}}


def test_a_package_at_two_versions_in_two_manifests_gives_two_rows_each_naming_its_own() -> None:
    """(a) at sync: each (package, version) row carries the manifest that pins it."""
    index = github_manifest_index(
        [
            _manifest(A, ("cryptography", "= 46.0.7"), ("requests", ">= 2.0")),
            _manifest(B, ("cryptography", "= 51.0.1")),
        ]
    )
    software = github_sbom_software(
        _sbom(("cryptography", "46.0.7"), ("cryptography", "51.0.1"), ("requests", "2.32.0")),
        repository="acme/mono",
        manifests=index,
    )
    by_version = {(s["product"], s["version"]): s for s in software}
    assert by_version[("cryptography", "46.0.7")]["manifest_path"] == [A]
    assert by_version[("cryptography", "51.0.1")]["manifest_path"] == [B]
    # A range names no version: it never ties one to a manifest.
    assert "manifest_path" not in by_version[("requests", "2.32.0")]


def test_the_stored_row_keeps_its_manifests_whole() -> None:
    merged = identity.merge_software(
        [
            identity.SourceRecord(
                source="github",
                external_id="1",
                software=[{"vendor": "", "product": "cryptography", "version": "46.0.7", "manifest_path": [A]}],
            )
        ]
    )
    assert merged[0]["manifest_paths"] == [A]
    assert store._manifest_text(merged[0]["manifest_paths"]) == A
    assert store._manifest_text([A, B]).splitlines() == [A, B]
    # Whole paths only under the column's bound.
    assert store._manifest_text(["x" * 300, "y" * 300]) == "x" * 300


def test_an_advisory_range_on_a_never_attributes_the_other_manifest_version_to_a() -> None:
    """(a) at read: 51.0.1 names B, never A; 46.0.7 names A with the advisory's scope and the advisory."""
    answer = versions.running_versions(
        [_row("46.0.7", A), _row("51.0.1", B)],
        product_label="cryptography",
        fixed_version="46.0.8",
        fixed_ranges=versions.signal_fix_ranges(EVIDENCES),
    )
    assert answer is not None
    rows = _by_version(answer)
    assert rows["46.0.7"]["status"] == "below_fixed"
    assert rows["46.0.7"]["manifests"] == [{"manifest_path": A, "scope": "runtime"}]
    assert "manifests_inferred" not in rows["46.0.7"]
    assert rows["51.0.1"]["manifests"] == [{"manifest_path": B}]
    assert all(m["manifest_path"] != A for m in rows["51.0.1"]["manifests"])
    assert "advisories" not in rows["51.0.1"]


def test_a_row_synced_before_names_the_advisory_manifests_as_inferred() -> None:
    answer = versions.running_versions(
        [_row("51.0.1")],
        product_label="cryptography",
        fixed_version="46.0.8",
        fixed_ranges=versions.signal_fix_ranges(EVIDENCES),
    )
    assert answer is not None
    row = _by_version(answer)["51.0.1"]
    assert row["manifests_inferred"] is True
    assert row["manifests"] == [{"manifest_path": A, "scope": "runtime"}]


def test_an_upgraded_manifest_resolves_the_case_on_the_new_read() -> None:
    """(c) A upgraded to 46.0.8 and resynced: the stored row is the new one, the case reads fixed."""
    answer = versions.running_versions(
        [_row("46.0.8", A), _row("51.0.1", B)],
        product_label="cryptography",
        fixed_version="46.0.8",
        fixed_ranges=versions.signal_fix_ranges(EVIDENCES),
    )
    assert answer is not None
    rows = _by_version(answer)
    assert "46.0.7" not in rows
    assert rows["46.0.8"]["status"] == "fixed"
    assert rows["46.0.8"]["manifests"] == [{"manifest_path": A, "scope": "runtime"}]
    assert answer["assets_below_fixed"] == 0


def _signal(installed: str = "") -> SimpleNamespace:
    return SimpleNamespace(source="signal", cve="CVE-2026-0001", installed_version=installed, assets=("acme/mono",))


def _reason(running: dict[str, Any] | None, *members: Any) -> str | None:
    """The marker's reason once the inventory answer *running* is read, the repository being the asset ``repo-1``."""
    marks = version_missing.marks_of(members, members)
    names = {"assets": {"acme/mono": "repo-1"}}
    version_missing.clear(marks, {"names": names}, version_missing.inventory_versions(running))
    reason = match.verdict(marks)["version_unverified_reason"]
    return str(reason) if reason else None


def _inventory(version: str, source: str = "github") -> dict[str, Any]:
    return {"devices": {"repo-1": {"versions": [version], "sources": [source]}}}


def test_inventory_running_versions_clear_no_running_version_reported() -> None:
    """(b) no signal installed_version, but the inventory reads a parsed version: not "not reported"."""
    assert match.unverified_reason([_signal()]) == match.UNVERIFIED_NOT_REPORTED
    assert _reason(_inventory("46.0.7"), _signal()) is None


def test_unparsed_or_non_inventory_versions_keep_the_marker() -> None:
    assert _reason(_inventory("unknown"), _signal()) == match.UNVERIFIED_NOT_REPORTED
    assert _reason(_inventory("46.0.7", "signal"), _signal()) == match.UNVERIFIED_NOT_REPORTED
    # "Not known" outcomes are unchanged by the inventory.
    unplaced = SimpleNamespace(
        source="opencti",
        cve="CVE-2026-0001",
        installed_version="17.1",
        version_outcomes=[{"version": "17.1", "outcome": "unknown"}],
        assets=("acme/mono",),
    )
    assert _reason(_inventory("17.1"), unplaced) == f"{match.UNVERIFIED_NOT_KNOWN} 17.1"
