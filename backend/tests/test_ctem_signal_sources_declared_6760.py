# SPDX-License-Identifier: Apache-2.0

"""#6760: the table of the CTEM trigger paths is what each source declares, and names none.

The table the shipped sources gave before they declared it is pinned: the sources of each
path, their order and which are off by default. An invented source, declared like a
provider package does, is then treated like them everywhere the table is read, with no
change in ``ctem_signal_sources``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.integrations import signal_sources as registry
from app.integrations.signal_sources import SignalSource, attack_surface_sources, register_signal_sources
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import source_paths
from app.services.ctem.signals.stored_routes import Route
from app.services.ctem.sources import added_sources as added
from app.services.ctem.sources import signal_routes as routes
from app.services.organization.profile import SignalSourcesSettings

#: ``~`` marks a source off by default.
SHIPPED: dict[str, str] = {
    "new_vulnerability": (
        "opencti:listener opencti:pir_playbook opencti:cases_reader github:listener defender:sync tenable:sync "
        "cloudflare:sync qualys:sync rapid7:sync crowdstrike:sync sentinelone:sync wiz:listener:vulnerability~ "
        "prisma_cloud:sync~ horizon3:sync~"
    ),
    "relevant_threat": "opencti:listener opencti:pir_playbook opencti:listener:indicator_sighting~",
    "code_flaw": (
        "aikido:listener github:listener github:listener:code_scanning~ gitlab:sync wiz:listener:configuration~ snyk:sync~ "
        "prisma_cloud:sync~"
    ),
    "proven_exploitable": "openaev:listener openaev:cases_reader attackiq:sync~ horizon3:sync~ picus:sync~",
    "new_exposure": (
        "openaev:listener openaev:listener:finding_created~ wiz:listener:exposure~ prisma_cloud:sync~ shodan:pass "
        "censys:pass gti:pass"
    ),
    "stale_asset": "openaev:listener shodan:pass censys:pass gti:pass xtm_one:pass",
    "surface_drift": "shodan:pass censys:pass gti:pass openaev:listener:asset_created~ runzero:sync~",
    "mitigation_regression": "openaev:listener attackiq:sync~ picus:sync~",
    "control_decay": "opencrq:pass",
    "credential_leak": (
        "aikido:listener opencti:listener github:listener:secret_scanning~ wiz:listener:secret~ okta:sync~ "
        "prisma_cloud:sync~ entra:sync~ horizon3:sync~"
    ),
    "third_party_event": "opencti:listener securityscorecard:sync~",
    "blind_spot": "opencrq:pass xtm_one:pass~",
}


def test_the_shipped_sources_give_the_table_they_had() -> None:
    now = {
        path: " ".join(s.key + ("" if s.default_on else "~") for s in row)
        for path, row in source_paths.PATH_SOURCES.items()
    }
    assert now == SHIPPED
    assert list(now) == list(SHIPPED)


def test_the_shipped_sources_keep_their_short_names() -> None:
    assert dict(sources.SIGNAL_PROVIDER_ALIASES) == {
        "mde": "defender",
        "mdatp": "defender",
        "falcon": "crowdstrike",
        "insightvm": "rapid7",
        "aad": "entra",
    }


def test_the_shipped_scanners_measure_and_the_others_do_not() -> None:
    connected = {s.provider for row in source_paths.PATH_SOURCES.values() for s in row}
    assert sources.measuring_source_keys(connected, {}) == [
        "aikido:listener",
        "crowdstrike:sync",
        "defender:sync",
        "github:listener",
        "github:listener:code_scanning",
        "gitlab:sync",
        "horizon3:sync",
        "prisma_cloud:sync",
        "qualys:sync",
        "rapid7:sync",
        "sentinelone:sync",
        "snyk:sync",
        "tenable:sync",
        "wiz:listener:configuration",
        "wiz:listener:vulnerability",
    ]


def test_the_attack_surface_pass_reads_the_providers_it_read() -> None:
    assert set(sources.attack_surface_providers()) == {"shodan", "censys", "gti"}


@pytest.fixture
def invented(monkeypatch: pytest.MonkeyPatch) -> None:
    """``zeta_scan``, a scanner with a source off by default, and ``eta_surface``, read by the attack-surface pass."""
    sources.attack_surface_providers()  # every provider package is imported, so the registry holds the shipped sources
    monkeypatch.setattr(registry, "_PROVIDERS", registry._PROVIDERS)
    register_signal_sources(
        "zeta_scan",
        SignalSource("new_vulnerability", "sync", "The Zeta sync reads a vulnerability"),
        SignalSource("code_flaw", "listener", "Zeta reports a flaw", name="flaw", default_on=False),
        SignalSource("credential_leak", "sync", "Zeta reads a leaked account", measures=False),
        aliases=("ztx",),
        order=35,
    )
    register_signal_sources("eta_surface", *attack_surface_sources())


def test_an_invented_source_is_listed_where_it_says(invented: None) -> None:
    keys = [s.key for s in source_paths.PATH_SOURCES["new_vulnerability"]]
    assert keys[keys.index("zeta_scan:sync") - 1] == "defender:sync"
    # Without an order of its own, a provider is listed last.
    assert [
        row[-1].key for row in (source_paths.PATH_SOURCES[p] for p in ("new_exposure", "stale_asset", "surface_drift"))
    ] == ["eta_surface:pass"] * 3
    row = next(r for r in added.catalog() if r["provider"] == "zeta_scan")
    assert row["needs_integration"] is True and row["kinds"] == ["listener", "sync"]
    assert row["paths"] == ["code_flaw", "credential_leak", "new_vulnerability"]


def test_an_invented_source_is_bound_switched_and_routed_like_the_others(invented: None) -> None:
    connected = {"zeta_scan": {"i-1"}}
    assert ("zeta_scan", "sync") in sources.sync_pairs(connected)
    nothing_set = SimpleNamespace(signal_sources=None)
    off = sources.parse_excluded(nothing_set)
    assert ("zeta_scan", "listener", "flaw") in off["code_flaw"]
    assert ("zeta_scan", "sync") not in off["new_vulnerability"]
    included = SignalSourcesSettings(included={"code_flaw": ["zeta_scan:listener:flaw"]})
    assert ("zeta_scan", "listener", "flaw") not in sources.parse_excluded(SimpleNamespace(signal_sources=included))[
        "code_flaw"
    ]
    assert routes.routes_from_profile(nothing_set, connected) >= {
        Route("new_vulnerability", "zeta_scan:sync"),
        Route("credential_leak", "zeta_scan:sync"),
    }


def test_an_invented_scanner_measures_only_when_it_says_so(invented: None, monkeypatch: pytest.MonkeyPatch) -> None:
    assert sources.measuring_source_keys({"zeta_scan"}, {}) == ["zeta_scan:listener:flaw", "zeta_scan:sync"]
    register_signal_sources(
        "zeta_scan", SignalSource("new_vulnerability", "sync", "The Zeta sync reads settings", measures=False)
    )
    assert sources.measuring_source_keys({"zeta_scan"}, {}) == []


def test_an_invented_source_answers_to_its_names(invented: None) -> None:
    assert sources.signal_provider_key("ztx") == "zeta_scan"
    assert sources.signal_provider_key("acme-zeta-scan-cloud") == "zeta_scan"
    assert sources.signal_provider_named_as_inventory_gap("blind_spot", "inventory:source:ztx") == "zeta_scan"


def test_the_attack_surface_pass_counts_an_invented_provider(invented: None) -> None:
    assert "eta_surface" in sources.attack_surface_providers()
    profile = SimpleNamespace(
        attack_surface=SimpleNamespace(enabled=True, integration="e-1", integrations=[]), evidence_health=None
    )
    # The evidence health pass is not the subject: no connected integration leaves it off.
    profile.evidence_health = SimpleNamespace(enabled=False, integration=None)
    assert added.pass_runs_on(profile, {"eta_surface": {"e-1"}}, [])["eta_surface"] == {"e-1"}


def test_the_table_follows_a_declaration_removed(invented: None, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "zeta_scan" in added.catalog_providers()
    monkeypatch.setattr(registry, "_PROVIDERS", {p: d for p, d in registry._PROVIDERS.items() if p != "zeta_scan"})
    assert "zeta_scan" not in added.catalog_providers()


def test_a_path_that_does_not_exist_is_refused(invented: None) -> None:
    register_signal_sources("zeta_scan", SignalSource("no_such_path", "sync", "Never"))
    with pytest.raises(ValueError, match="no_such_path"):
        source_paths.PATH_SOURCES.get("new_vulnerability")
