# SPDX-License-Identifier: Apache-2.0

"""#2840: the attack-surface pass declares an asset by its FQDN, IP and bare hostname, not only its name."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.services.ctem.cases import observed_hosts
from app.services.ctem.surface import attack_surface as surface
from app.services.organization import profile as oc

NOW = datetime(2026, 11, 28, 18, 0, tzinfo=UTC)
PREVIOUS = observed_hosts.PreviousPass(at=NOW - timedelta(days=1), statuses={"shodan|filigran.io": "complete"})


def _profile(*assets: dict[str, Any]) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "owned_domains": ["filigran.io"],
            "address_ranges": ["203.0.113.0/24"],
            "assets_exposure": [{"internet_facing": "yes", "criticality": "high", **a} for a in assets],
        }
    )


def _obs(host: str, ip: str, *ports: int) -> surface.Observation:
    return surface.Observation(host=host, ip=ip, ports=[surface.Port(p) for p in ports])


def _base(host: str, *ports: int) -> surface.Baseline:
    return surface.Baseline(host=host, ports=tuple(f"{p}/tcp" for p in ports), last_seen_at=NOW - timedelta(days=1))


def _diff(profile: oc.OrganizationProfile, obs: surface.Observation, before: surface.Baseline | None):
    baseline = {"seed.filigran.io": _base("seed.filigran.io", 443)}
    if before is not None:
        baseline[before.host] = before
    return surface.diff(profile, [obs], baseline, now=NOW, provider="shodan", previous=PREVIOUS)


def test_an_asset_is_declared_by_its_fqdn_when_its_name_differs() -> None:
    profile = _profile({"name": "eu-west-worker-008", "fqdn": "worker-008.eu-west.filigran.io"})
    host = "worker-008.eu-west.filigran.io"
    found = _diff(profile, _obs(host, "203.0.113.8", 22, 111), _base(host, 22))
    assert [f.trigger_path for f in found] == ["new_exposure"]
    assert found[0].evidence["asset"] == "eu-west-worker-008"
    assert found[0].evidence["declared_by"] == "fqdn"
    assert not [f for f in _diff(profile, _obs(host, "203.0.113.8", 22), None) if f.trigger_path == "surface_drift"]


def test_an_asset_is_declared_by_one_of_its_ips_when_names_differ() -> None:
    profile = _profile({"name": "eu-west-worker-009", "ip": ["198.51.100.4", "203.0.113.9"]})
    host = "worker-009.eu-west.filigran.io"
    found = _diff(profile, _obs(host, "203.0.113.9", 22, 8080), _base(host, 22))
    assert [f.trigger_path for f in found] == ["new_exposure"]
    assert found[0].evidence["declared_by"] == "ip"


def test_a_foreign_name_on_a_declared_ip_stays_out_of_scope() -> None:
    """A provider name outside the owned domains on a declared address is context, never the asset."""
    profile = _profile({"name": "eu-west-worker-009", "internet_facing": "no", "ip": ["198.51.100.4"]})
    declared = observed_hosts.declared_hosts(profile)
    assert observed_hosts.declared_match(declared, "tenant.other-hosting.net", "198.51.100.4") == (None, "")
    assert observed_hosts.declared_match(declared, "worker-009.filigran.io", "198.51.100.4")[1] == "ip"
    assert observed_hosts.declared_match(declared, "198.51.100.4", "198.51.100.4")[1] == "ip"
    out_of_scope: dict[str, str] = {}
    found = surface.diff(
        profile,
        [_obs("tenant.other-hosting.net", "198.51.100.4", 443)],
        {"seed.filigran.io": _base("seed.filigran.io", 443)},
        now=NOW,
        provider="shodan",
        previous=PREVIOUS,
        out_of_scope=out_of_scope,
    )
    assert [f for f in found if f.host == "tenant.other-hosting.net"] == []
    assert out_of_scope == {"tenant.other-hosting.net": "198.51.100.4"}


def test_a_bare_hostname_declares_only_a_name_under_an_owned_domain() -> None:
    profile = _profile({"name": "Application server", "hostname": "app"})
    owned = _diff(profile, _obs("app.filigran.io", "203.0.113.30", 22, 443), _base("app.filigran.io", 22))
    assert [(f.trigger_path, f.evidence.get("declared_by")) for f in owned] == [("new_exposure", "hostname")]
    declared = observed_hosts.declared_hosts(profile)
    assert observed_hosts.declared_match(declared, "app.other-domain.com", "192.0.2.30") == (None, "")
    assert observed_hosts.declared_match(declared, "app", "") == (None, "")


def test_an_fqdn_in_the_hostname_field_never_gives_a_first_label_key() -> None:
    """#2837: the hostname key comes only from a bare name."""
    profile = _profile({"name": "api server", "hostname": "api.other-domain.com"})
    assert observed_hosts.declared_match(observed_hosts.declared_hosts(profile), "api.filigran.io", "203.0.113.31") == (
        None,
        "",
    )


def test_the_first_asset_holding_a_key_keeps_it() -> None:
    profile = _profile(
        {"name": "first", "fqdn": "db.filigran.io"},
        {"name": "second", "fqdn": "db.filigran.io", "ip": ["203.0.113.40"]},
    )
    declared = observed_hosts.declared_hosts(profile)
    assert observed_hosts.declared_match(declared, "db.filigran.io")[0].name == "first"
    assert observed_hosts.declared_match(declared, "x.filigran.io", "203.0.113.40")[0].name == "second"


def test_held_findings_use_the_same_index() -> None:
    profile = _profile({"name": "eu-west-worker-008", "fqdn": "worker-008.eu-west.filigran.io"})
    declared = observed_hosts.declared_hosts(profile)
    row = surface.Baseline(
        host="worker-008.eu-west.filigran.io",
        ports=("22/tcp",),
        last_seen_at=NOW,
        signalled=(surface.REARM_NEW_HOST,),
        ip="203.0.113.8",
    )
    assert surface.held_findings(row, declared) == []
    exposure = "new_exposure:attack_surface:worker-008.eu-west.filigran.io:port:111/tcp"
    port_row = surface.Baseline(
        host=row.host, ports=row.ports, last_seen_at=NOW, signalled=(surface.rearm_mark(exposure),), ip=row.ip
    )
    found = surface.held_findings(port_row, declared)
    assert [f.dedupe_key for f in found] == [exposure]
    assert found[0].evidence["declared_by"] == "fqdn"
