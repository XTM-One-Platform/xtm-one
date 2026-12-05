# SPDX-License-Identifier: Apache-2.0

"""#3950: adding an attack-surface provider never turns the ports it reports first into drift."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.services import ctem_attack_surface as surface
from app.services import organization_context as oc

NOW = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)
SHODAN = "shodan|corp.example"
CENSYS = "censys|corp.example"


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "owned_domains": ["corp.example"],
            "address_ranges": ["203.0.113.0/24"],
            "assets_exposure": [{"name": "shop.corp.example", "internet_facing": "yes", "criticality": "high"}],
        }
    )


def _base(host: str, *ports: int) -> surface.Baseline:
    return surface.Baseline(
        host=host, ports=tuple(f"{p}/tcp" for p in ports), last_seen_at=NOW - timedelta(days=1), ip="203.0.113.10"
    )


def _obs(host: str, read: str, *ports: int) -> surface.Observation:
    return surface.Observation(
        host=host, ip="203.0.113.10", ports=[surface.Port(p) for p in ports], reads=[read]
    )


def _pass(statuses: dict[str, str]) -> surface.PreviousPass:
    return surface.PreviousPass(at=NOW - timedelta(days=1), statuses=statuses)


def _run(
    per_reader: list[tuple[str, list[surface.Observation]]],
    baseline: dict[str, surface.Baseline],
    previous: surface.PreviousPass,
    **kw: Any,
) -> tuple[list[surface.Finding], dict[str, str]]:
    merged = surface.merge_observations(per_reader)
    withheld_ports: dict[str, str] = {}
    found = surface.diff(
        _profile(),
        merged,
        baseline,
        now=NOW,
        provider="+".join(p for p, _ in per_reader),
        previous=previous,
        statuses={SHODAN: "complete", CENSYS: "complete"},
        withheld_ports=withheld_ports,
        **kw,
    )
    return found, withheld_ports


def _port_findings(found: list[surface.Finding]) -> list[tuple[str, str, str]]:
    return [(f.trigger_path, f.host, f.detail) for f in found if f.detail.startswith("port:")]


def test_ports_a_newly_added_provider_reports_first_join_the_baseline_silently() -> None:
    """The acceptance case: a Shodan baseline with no ports, Censys added, its ports raise nothing."""
    baseline = {"dev.corp.example": _base("dev.corp.example"), "shop.corp.example": _base("shop.corp.example")}
    found, withheld = _run(
        [
            ("shodan", [_obs("dev.corp.example", SHODAN), _obs("shop.corp.example", SHODAN)]),
            ("censys", [_obs("dev.corp.example", CENSYS, 80, 443), _obs("shop.corp.example", CENSYS, 80)]),
        ],
        baseline,
        _pass({SHODAN: "complete"}),
    )
    assert _port_findings(found) == []
    assert withheld == {
        "dev.corp.example 80/tcp": "previous_read_missing",
        "dev.corp.example 443/tcp": "previous_read_missing",
        "shop.corp.example 80/tcp": "previous_read_missing",
    }


def test_a_port_an_established_read_had_not_seen_is_still_raised() -> None:
    """Once both providers were read, a port neither saw before is new (path 5 and path 7)."""
    baseline = {"dev.corp.example": _base("dev.corp.example", 80), "shop.corp.example": _base("shop.corp.example", 80)}
    found, withheld = _run(
        [
            ("shodan", [_obs("dev.corp.example", SHODAN), _obs("shop.corp.example", SHODAN)]),
            ("censys", [_obs("dev.corp.example", CENSYS, 80, 8443), _obs("shop.corp.example", CENSYS, 80, 8443)]),
        ],
        baseline,
        _pass({SHODAN: "complete", CENSYS: "complete"}),
    )
    assert sorted(_port_findings(found)) == [
        ("new_exposure", "shop.corp.example", "port:8443/tcp"),
        ("surface_drift", "dev.corp.example", "port:8443/tcp"),
    ]
    assert withheld == {}
    drift = next(f for f in found if f.host == "dev.corp.example")
    assert drift.evidence["port_reads"] == [CENSYS]
    assert drift.evidence["previous_pass_at"] == (NOW - timedelta(days=1)).isoformat()


def test_a_port_reported_by_an_established_read_and_the_new_one_is_raised() -> None:
    """The new provider never hides a port the established read now sees for the first time."""
    found, _ = _run(
        [
            ("shodan", [_obs("dev.corp.example", SHODAN, 8080)]),
            ("censys", [_obs("dev.corp.example", CENSYS, 8080)]),
        ],
        {"dev.corp.example": _base("dev.corp.example")},
        _pass({SHODAN: "complete"}),
    )
    assert _port_findings(found) == [("surface_drift", "dev.corp.example", "port:8080/tcp")]


def test_a_port_whose_only_read_was_truncated_before_is_withheld_with_that_reason() -> None:
    found, withheld = _run(
        [("censys", [_obs("dev.corp.example", CENSYS, 443)])],
        {"dev.corp.example": _base("dev.corp.example")},
        _pass({SHODAN: "complete", CENSYS: "truncated"}),
    )
    assert _port_findings(found) == []
    assert withheld == {"dev.corp.example 443/tcp": "previous_read_truncated"}


def test_without_a_recorded_previous_pass_the_ports_compare_with_the_baseline_as_before() -> None:
    merged = surface.merge_observations([("censys", [_obs("dev.corp.example", CENSYS, 443)])])
    found = surface.diff(
        _profile(), merged, {"dev.corp.example": _base("dev.corp.example")}, now=NOW, provider="censys"
    )
    assert _port_findings(found) == [("surface_drift", "dev.corp.example", "port:443/tcp")]


def test_merge_keeps_the_reads_that_reported_each_port() -> None:
    merged = surface.merge_observations(
        [
            ("shodan", [_obs("dev.corp.example", SHODAN, 22)]),
            ("censys", [_obs("dev.corp.example", CENSYS, 22, 443)]),
        ]
    )
    assert merged[0].port_reads == {"22/tcp": [SHODAN, CENSYS], "443/tcp": [CENSYS]}
