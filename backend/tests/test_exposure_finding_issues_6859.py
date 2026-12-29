"""#6859: two flaws of one package or file are two findings, and a finding names every source issue behind it."""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.github.code_findings import github_signal_fields
from app.integrations.providers.gitlab.code_findings import signal_fields
from app.integrations.providers.snyk import signals as snyk
from app.services import exposure_finding_issues as issues
from app.services import exposure_findings as ef
from app.services.ctem.signals.signal_listeners import match
from app.services.ctem.sources import code_findings as ctem_code_findings

REPO = {"id": 7, "full_name": "acme/shop"}


def _rows(*fields: dict[str, Any] | None, path: str = "code_flaw") -> list[ef.FindingRow]:
    rows = [ef.from_signal_fields(f or {}, asset_key="acme/shop", trigger_path=path) for f in fields]
    assert all(rows)
    return issues.unique_rows([r for r in rows if r])


def _aikido(issue_id: int, severity: str, **body: Any) -> dict[str, Any]:
    issue = {"issue_id": issue_id, "severity": severity, "code_repo_name": "acme/shop", "code_repo_id": 7, **body}
    found = match("aikido", "issue_open_created", {"event_type": "issue.open.created", "payload": issue})
    assert found is not None
    return found[1]


def _dependabot(number: int, severity: str, ghsa: str) -> dict[str, Any]:
    alert = {
        "number": number,
        "dependency": {"package": {"name": "lodash", "ecosystem": "npm"}, "manifest_path": "yarn.lock"},
        "security_advisory": {"ghsa_id": ghsa, "severity": severity},
        "security_vulnerability": {"severity": severity},
    }
    fields = github_signal_fields({"kind": "dependabot", "alert": alert, "repository": REPO})
    assert fields is not None
    return fields


def _gitlab(vuln: int, severity: str) -> dict[str, Any] | None:
    return signal_fields(
        {"external_id": f"7:{vuln}", "package": "lodash", "manifest_path": "yarn.lock", "severity": severity}
    )


def _snyk(issue_id: str, severity: str, snyk_id: str) -> dict[str, Any] | None:
    finding = {"external_id": f"org:{issue_id}", "package": "lodash", "severity": severity, "snyk_id": snyk_id}
    return snyk.issue_signal_fields({**finding, "project_name": "acme/shop:package.json"})


DEP = {"type": "open_source", "affected_package": "lodash"}
SAST = {"type": "sast", "affected_file": "src/db.py"}


@pytest.mark.parametrize(
    "pair",
    [
        (
            _aikido(1, "high", cve_id="GHSA-aaaa-bbbb-cccc", **DEP),
            _aikido(2, "low", cve_id="GHSA-dddd-eeee-ffff", **DEP),
        ),
        (_aikido(1, "high", cve_id="AIKIDO-2026-1", **DEP), _aikido(2, "low", cve_id="AIKIDO-2026-2", **DEP)),
        (_aikido(1, "high", rule="SQL injection", **SAST), _aikido(2, "low", rule="Weak hash", **SAST)),
        (
            _aikido(1, "high", type="leaked_secret", affected_file=".env"),
            _aikido(2, "low", type="leaked_secret", affected_file=".env"),
        ),
        (_dependabot(1, "high", "GHSA-2222-3333-4444"), _dependabot(2, "low", "GHSA-5555-6666-7777")),
        (_gitlab(1, "high"), _gitlab(2, "low")),
        (_snyk("a", "high", "SNYK-JS-1"), _snyk("b", "low", "SNYK-JS-2")),
    ],
)
def test_two_flaws_are_two_findings_whatever_the_order(pair: tuple[dict[str, Any], dict[str, Any]]) -> None:
    for order in (pair, pair[::-1]):
        rows = _rows(*order)
        assert sorted(r.severity for r in rows) == ["high", "low"], [r.finding_key for r in rows]
        assert {r.external_id for r in rows} == {f["external_id"] for f in pair}


def test_one_flaw_read_twice_is_one_finding() -> None:
    [row] = _rows(*[_dependabot(1, "high", "GHSA-2222-3333-4444")] * 2)
    assert row.finding_key == "code:GHSA-2222-3333-4444/lodash@yarn.lock" and row.other_issues is None


def test_one_cve_on_two_packages_names_both_issues_led_by_the_most_severe() -> None:
    high = _aikido(1, "high", cve_id="CVE-2026-1000", **DEP)
    low = _aikido(2, "low", cve_id="CVE-2026-1000", type="open_source", affected_package="lodash-es")
    for order in ((high, low), (low, high)):
        [row] = _rows(*order)
        assert (row.finding_key, row.severity, row.external_id) == ("CVE-2026-1000", "high", "1")
        assert issues.issue_ids(row) == ["1", "2"] and row.software_product == "lodash"
        assert row.other_issues and row.other_issues["2"]["software_product"] == "lodash-es"
        assert row.other_issues["2"]["severity"] == "low"


def test_one_cve_in_two_products_of_a_device_names_both() -> None:
    def product(name: str, severity: str) -> dict[str, Any] | None:
        finding = {"external_id": f"dev:{name}", "cve_id": "CVE-2026-2000", "product": name, "severity": severity}
        return ctem_code_findings.defender_signal_fields({**finding, "version": "1.0"})

    [row] = _rows(product("chrome", "critical"), product("edge", "medium"), path="new_vulnerability")
    assert (row.external_id, row.software_product, row.severity) == ("dev:chrome", "chrome", "critical")
    assert row.other_issues == {
        "dev:edge": {
            "severity": "medium",
            "installed_version": "1.0",
            "software_product": "edge",
            "title": "CVE-2026-2000",
        }
    }


def test_a_line_that_moves_keeps_its_key() -> None:
    before = _aikido(1, "high", rule="SQL injection", start_line=10, **SAST)
    after = _aikido(1, "high", rule="SQL injection", start_line=12, **SAST)
    assert _rows(before)[0].finding_key == _rows(after)[0].finding_key == "id:1"


def test_a_check_on_a_host_stays_the_check() -> None:
    assert ef.finding_key({"check_id": "tls-weak"}, external_id="host:tls-weak") == "check:tls-weak"
    assert (
        ef.finding_key({"rule_id": "py/sql", "affected_file": "a.py"}, external_id="7:code:3")
        == "check:py/sql#7:code:3"
    )
    assert ef.key_words({"finding_key": "check:py/sql#7:code:3", "external_id": "7:code:3"}) == "check:py/sql"


def test_a_row_split_in_its_issues_folds_back_the_same() -> None:
    [row] = _rows(
        _aikido(1, "high", cve_id="CVE-2026-1000", **DEP),
        _aikido(2, "low", cve_id="CVE-2026-1000", **DEP),
        _aikido(3, "high", cve_id="CVE-2026-1000", **DEP),
    )
    assert row.external_id == "3"
    assert issues.fold(issues.split(row)) == row
