# SPDX-License-Identifier: Apache-2.0

"""CTEM decides from data, never from the name of a product (architecture invariant 18).

A rule written for one product - a table of its releases, a regular expression on
its name, ``names_macos`` - fixes the incident that revealed it and sends every
other product down another path. This guard reads every ``ctem_*.py`` and
``exposure_*.py`` module of ``app/`` and refuses the name of a product, an operating
system, a framework or a vendor in a module table, a regular expression, a
comparison, a text test, or the name of a function, a class or a constant.

What replaces such a rule: the ranges and the fixes the sources state, the release
lines seen in the data, CPE and purl fields. When they do not decide, the answer is
unknown and the fleet reads the device.

``tests/product_rules.py`` reads the names from the repository's own data, so a
product nothing in the repository names is not caught, nor a word the code also uses
as an identifier (``redis``). A call to a rule that exists is not counted again: the
rule itself is what goes.

The counts of :data:`PRODUCT_RULES` and :data:`SOURCE_NAMES` only shrink: a new
occurrence fails, and so does a count left above what the module holds.
"""

from __future__ import annotations

import ast
from collections import Counter

import pytest

from tests import app_sources, product_rules

GUARDED_PREFIXES = ("ctem_", "exposure_")

#: Filigran's own platforms are parts of this product, not products it reads about.
OWN_PLATFORMS = frozenset({"filigran ai", "openaev", "opencrq", "opencti"})

#: Modules that read one source, or hold one reader per source: they may name the sources, never a product.
SOURCE_ADAPTERS: dict[str, str] = {
    "services/ctem_aikido_bare_name_repair.py": "repairs the signals Aikido sent",
    "services/ctem_aikido_repo_names.py": "reads Aikido's repository names",
    "services/ctem_aikido_subject.py": "reads the subject of an Aikido issue",
    "services/ctem_attack_surface.py": "one reader per attack surface source",
    "services/ctem_background_passes.py": "the registry of the source passes",
    "services/ctem_code_findings.py": "one reader per code host",
    "services/ctem_code_findings_sync.py": "one pass per code host",
    "services/ctem_control_source_members.py": "reads Defender's members",
    "services/ctem_crypto_inventory.py": "maps each source's cryptography fields",
    "services/ctem_crypto_sync.py": "reads each source's cryptography",
    "services/ctem_dependabot_close_guard.py": "reads the manifests GitHub and GitLab hold",
    "services/ctem_dependabot_gone.py": "reads GitHub's Dependabot alerts",
    "services/ctem_identity_risk.py": "reads Entra's risky users",
    "services/ctem_okta_risk_events.py": "reads Okta's risk events",
    "services/ctem_prisma_alerts.py": "reads Prisma Cloud's alerts",
    "services/ctem_runzero_unknown_assets.py": "reads runZero's assets",
    "services/ctem_scanner_findings.py": "one reader per scanner",
    "services/ctem_signal_listeners.py": "one extractor per webhook source",
    "services/ctem_snyk_issues.py": "reads Snyk's issues",
    "services/ctem_supplier_ratings.py": "reads SecurityScorecard's ratings",
    "services/ctem_surface_crypto.py": "maps Shodan and Censys certificates",
    "services/ctem_wiz_findings.py": "reads Wiz's findings",
}

#: ``(module, definition)`` holding a standard vocabulary, a format or a display name. None may decide whether a
#: device is vulnerable.
VOCABULARIES: dict[tuple[str, str], str] = {
    ("services/ctem_case_versions.py", "_ECOSYSTEM_ALIASES"): "package ecosystem names, mapped to their purl type",
    ("services/ctem_control_source_members.py", "SOURCE_LABEL"): "display name of the source",
    ("services/ctem_dependabot_close_guard.py", "_CARGO_SECTIONS"): "sections of an ecosystem's manifest format",
    ("services/ctem_dependabot_close_guard.py", "_cargo_tables"): "reader of an ecosystem's manifest format",
    ("services/ctem_dependabot_close_guard.py", "declared_ranges"): "picks the manifest reader of an ecosystem",
    ("services/ctem_dependabot_close_guard.py", "is_declaration_manifest"): "manifest file names of each ecosystem",
    ("services/ctem_identity_risk.py", "_GRAPH"): "address of the source's API",
    ("services/ctem_pqc_compliance.py", "REQUIREMENTS"): "the published requirements and their text",
    ("services/ctem_product_identity.py", "ECOSYSTEM_TARGETS"): "purl types and the CPE target_sw words of each",
    ("services/ctem_signals.py", "PROVIDER_NAMES"): "display name of each source",
}

_TIME = "time windows, not the operating system"
#: ``(module, name)`` where the word means something else.
OTHER_MEANINGS: dict[tuple[str, str], str] = {
    ("agents/ctem_ai_security.py", "mitre atlas"): "the public knowledge base of attacks on AI systems",
    ("agents/ctem_third_party_risk.py", "acme"): "an invented company, in the example of a schema",
    ("services/builtin_tools/ctem_admin.py", "windows"): _TIME,
    ("services/ctem_case_delete.py", "flow"): "the platform's own flows",
    ("services/ctem_case_loop.py", "someone"): "the pronoun, a vendor in a fixture",
    ("services/ctem_case_stall.py", "someone"): "the pronoun, a vendor in a fixture",
    ("services/ctem_metrics_collector.py", "mitre attack"): "the public knowledge base of attack techniques",
    ("services/ctem_pass_runs.py", "slack"): "spare time before a limit",
    ("services/ctem_primary_assets.py", "installer"): "the common noun",
    ("services/ctem_signal_inbox_metrics.py", "windows"): _TIME,
    ("services/ctem_signal_purge.py", "windows"): _TIME,
    ("services/ctem_signal_resync.py", "windows"): _TIME,
    ("services/ctem_signal_retention.py", "windows"): _TIME,
    ("services/ctem_validation_healthcheck.py", "xdr"): "a class of tool (EDR, XDR, SIEM), not one product",
}

#: Rules on a product, a system, a framework or its vendor, to be replaced: occurrences per module and name.
#: Lower a count with the rule you replace, never raise one.
PRODUCT_RULES: dict[str, dict[str, int]] = {
    "services/ctem_case_asset_table.py": {"windows": 7},
    "services/ctem_case_gate_products.py": {
        "centos": 1,
        "debian": 1,
        "linux": 4,
        "oracle": 1,
        "redhat": 1,
        "ubuntu": 3,
    },
    "services/ctem_case_loop.py": {"macos": 1, "windows": 1},
    "services/ctem_case_title_count.py": {"ios": 1, "macos": 1, "windows": 1},
    "services/ctem_case_unaffected_close.py": {"windows": 1},
    "services/ctem_case_versions.py": {
        "android": 5,
        "apple": 7,
        "chrome os": 1,
        "chromeos": 6,
        "google": 2,
        "google chrome": 1,
        "ios": 5,
        "ipados": 4,
        "iphone os": 2,
        "linux": 1,
        "mac os": 2,
        "mac os x": 2,
        "macos": 13,
        "microsoft edge": 4,
        "microsoft windows": 1,
        "windows": 10,
    },
    "services/ctem_detection_platform.py": {"google": 1, "microsoft": 1},
    "services/ctem_fixed_version.py": {
        "android": 2,
        "apple": 4,
        "chrome os": 1,
        "chromeos": 3,
        "ios": 4,
        "ipados": 2,
        "iphone os": 1,
        "linux": 2,
        "mac os": 5,
        "mac os x": 3,
        "macos": 30,
        "os x": 2,
        "osx": 1,
        "windows": 6,
    },
    "services/ctem_primary_assets.py": {
        "android": 1,
        "apple": 3,
        "chrome os": 1,
        "chromeos": 1,
        "darwin": 1,
        "gnu linux": 1,
        "golang": 1,
        "ios": 1,
        "ipados": 1,
        "linux": 1,
        "mac os": 1,
        "mac os x": 1,
        "macos": 4,
        "microsoft": 4,
        "microsoft windows": 1,
        "os x": 1,
        "osx": 1,
        "php": 1,
        "ruby": 1,
        "rust": 1,
        "windows": 4,
    },
    "services/ctem_scope_gate.py": {"macos": 2},
    "services/ctem_validation_scopes.py": {"darwin": 1, "mac os": 1, "os x": 1, "osx": 1},
}

#: Sources named in a module every source shares, to be declared by the source: occurrences per module and name.
#: Lower a count with the name you remove, never raise one.
SOURCE_NAMES: dict[str, dict[str, int]] = {
    "services/ctem_case_asset_retire.py": {"github": 1, "gitlab": 1},
    "services/ctem_cases_view.py": {"runzero": 1, "splunk": 1},
    "services/ctem_data_context_loop.py": {"purview": 1},
    "services/ctem_detection_platform.py": {"flow": 1, "xdr": 1},
    "services/ctem_exposure_title.py": {"runzero": 1},
    "services/ctem_inventory_staleness.py": {"github": 1, "gitlab": 1},
    "services/ctem_repository_scope_repair.py": {"github": 3},
    "services/ctem_scope_gate.py": {"aikido": 2, "defender": 1, "github": 2},
    "services/ctem_scope_gate_store.py": {"github": 7},
    "services/ctem_sensor_coverage.py": {"crowdstrike": 1, "defender": 1, "sentinelone": 1, "tanium": 1},
    "services/ctem_signal_resync.py": {"aikido": 10, "github": 13, "gitlab": 4},
    "services/ctem_signal_sources.py": {
        "aikido": 2,
        "censys": 1,
        "cloudflare": 3,
        "crowdstrike": 3,
        "defender": 4,
        "entra": 3,
        "github": 4,
        "gti": 1,
        "okta": 3,
        "prisma cloud": 4,
        "qualys": 2,
        "rapid7": 3,
        "runzero": 2,
        "securityscorecard": 1,
        "sentinelone": 2,
        "shodan": 1,
        "snyk": 2,
        "tenable": 2,
        "wiz": 7,
    },
    "services/ctem_ticketing.py": {"github": 9, "jira": 24, "servicenow": 12},
    "services/ctem_ticketing_targets.py": {"github": 2},
    "services/ctem_upgrade_repairs.py": {"aikido": 1},
}


def _kept(module: str, found: product_rules.Finding) -> bool:
    """Whether *found* is declared: an own platform, a vocabulary, another meaning, or an adapter naming a source."""
    kind = product_rules.kind_of(found.name)
    if found.name in OWN_PLATFORMS or kind == "ordinary":
        return True
    if (module, found.holder) in VOCABULARIES or (module, found.name) in OTHER_MEANINGS:
        return True
    return kind == "provider" and module in SOURCE_ADAPTERS


def _left(module: str, rows: list[product_rules.Finding], *, sources: bool) -> list[product_rules.Finding]:
    return [r for r in rows if not _kept(module, r) and (product_rules.kind_of(r.name) == "provider") == sources]


@pytest.fixture(scope="module")
def guarded() -> dict[str, list[product_rules.Finding]]:
    """Every guarded module, relative to ``app/`` -> its findings."""
    return {
        app_sources.relative(path): product_rules.findings(app_sources.tree(path))
        for path in app_sources.python_files()
        if path.name.startswith(GUARDED_PREFIXES)
    }


@pytest.mark.parametrize(
    ("baseline", "sources"), [(PRODUCT_RULES, False), (SOURCE_NAMES, True)], ids=["product rules", "source names"]
)
def test_the_baseline_only_shrinks(
    guarded: dict[str, list[product_rules.Finding]], baseline: dict[str, dict[str, int]], sources: bool
) -> None:
    known_names = {" ".join(name) for name in product_rules.vocabulary()}
    lost = {name for names in baseline.values() for name in names} - known_names
    assert not lost, (
        f"No data product_rules.vocabulary() reads names {sorted(lost)} any more: restore the fixture that did"
    )
    added, stale = [], [f"{module}: no such module" for module in baseline.keys() - guarded.keys()]
    for module, rows in guarded.items():
        left, known = _left(module, rows, sources=sources), baseline.get(module, {})
        counts = Counter(r.name for r in left)
        for name in sorted(counts.keys() | known.keys()):
            if counts[name] > known.get(name, 0):
                where = ", ".join(f"line {r.line} ({r.form} in {r.holder or 'module'})" for r in left if r.name == name)
                added.append(f"{module}: {name!r} {counts[name]} time(s), {known.get(name, 0)} known: {where}")
            elif counts[name] < known.get(name, 0):
                stale.append(f"{module}: {name!r} is {counts[name]} now, the baseline says {known[name]}")
    assert not added, (
        "CTEM names a product, a system or a source in its logic (invariant 18). Decide from the data (stated ranges, "
        "fixes, CPE and purl fields), else answer unknown and let the fleet read the device. Never raise the baseline; "
        "a word that means something else goes to OTHER_MEANINGS with its reason:\n" + "\n".join(added)
    )
    assert not stale, "Rules were removed: lower the baseline to match.\n" + "\n".join(stale)


def test_every_declaration_is_used(guarded: dict[str, list[product_rules.Finding]]) -> None:
    holders = {(module, r.holder) for module, rows in guarded.items() for r in rows}
    names = {(module, r.name) for module, rows in guarded.items() for r in rows}
    sources = {m for m, rows in guarded.items() if any(product_rules.kind_of(r.name) == "provider" for r in rows)}
    unused = [*(VOCABULARIES.keys() - holders), *(OTHER_MEANINGS.keys() - names), *(SOURCE_ADAPTERS.keys() - sources)]
    assert not unused, f"Declared, but the module names nothing there any more, remove: {unused}"


#: The product list and the function two CTEM fixes proposed, then each other form the guard refuses.
REFUSED: dict[str, tuple[str, set[str]]] = {
    "a list of products": (
        "_PARALLEL_MAJORS = frozenset(program_key(name) for name in "
        "(*('Node.js', 'PHP', 'OpenJDK'), *('.NET Framework', 'MySQL'), *('Tomcat', 'OpenSSL')))",
        {"node js", "php", "net framework", "mysql", "tomcat", "openssl"},
    ),
    "a function": ("def names_net_framework(product): ...", {"net framework"}),
    "a method": ("class Reader:\n    async def macos_status(self): ...", {"macos"}),
    "a class": ("class WindowsBuild: ...", {"windows"}),
    "a constant": ("MACOS_LINES = load()", {"macos"}),
    "a list in a function": ("def f(x):\n    return any(x == n for n in ['Firefox'])", {"firefox"}),
    "the keys of a table": ("BUILDS = {'Windows 11 24H2': '10.0.26100'}", {"windows"}),
    "a regular expression": (
        "P = re.compile(r'(?:microsoft )?\\.net framework(?: \\d)?')",
        {"microsoft", "net framework"},
    ),
    "an optional gap": ("def f(x):\n    return re.search(r'\\bmac ?os\\b', x)", {"mac os", "macos"}),
    "an equality": ("def f(key):\n    return key == 'macos'", {"macos"}),
    "a word in a text": ("def f(name):\n    return 'chrome' in name", {"chrome"}),
    "a membership": ("def f(name):\n    return name in {'ubuntu', 'debian'}", {"ubuntu", "debian"}),
    "a prefix": ("def f(name):\n    return name.startswith('microsoft ')", {"microsoft"}),
    "a suffix": ("def f(name):\n    return name.endswith(('-x', ' for Mac OS X'))", {"mac os x"}),
    "a match": ("def f(name):\n    match name:\n        case 'linux':\n            return 1", {"linux"}),
}


@pytest.mark.parametrize(("source", "names"), REFUSED.values(), ids=REFUSED.keys())
def test_each_refused_form_is_caught(source: str, names: set[str]) -> None:
    found = product_rules.findings(ast.parse(source))
    assert names <= {r.name for r in _left("services/ctem_new.py", found, sources=False)}


@pytest.mark.parametrize(
    "source",
    [
        'def f():\n    """macOS and Windows devices."""\n    log("read on Windows")',
        "def f(case):\n    return case['os_family'] == case['fix_os_family']",
        "def release_lines(versions):\n    return {v.split('.')[0] for v in versions}",
        "FIELDS = ('product', 'vendor', 'name', 'node')",
    ],
    ids=["prose", "data against data", "a generic rule", "ordinary words"],
)
def test_generic_code_passes(source: str) -> None:
    assert [r for r in product_rules.findings(ast.parse(source)) if not _kept("services/ctem_new.py", r)] == []


def test_an_adapter_names_its_source_but_no_product() -> None:
    rows = product_rules.findings(ast.parse("def read(x):\n    return x == 'wiz' or x == 'macos'"))
    assert {r.name for r in rows if not _kept("services/ctem_wiz_findings.py", r)} == {"macos"}
    assert {r.name for r in rows if not _kept("services/ctem_new.py", r)} == {"wiz", "macos"}
