# SPDX-License-Identifier: Apache-2.0

"""#7331: only what the scope gate calls an exposure is stored as one, and a CVE finding is keyed on its CVE."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.crowdstrike import findings as crowdstrike
from app.integrations.providers.openaev.signal_resync import finding_delivery
from app.services import exposure_findings as ef
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import source_status
from app.services.ctem.sources import added_sources as added

CVE = "CVE-2024-6387"


def _stored(kind: str, value: str, *, source: str = "", **facts: Any) -> ef.FindingRow | None:
    raw = {
        "finding_id": "f1",
        "finding_type": kind,
        "finding_value": value,
        "finding_assets": [{"asset_id": "a-1", "asset_name": "SRV-1"}],
        **facts,
    }
    found = listeners.match("openaev", "finding_created", finding_delivery(raw, "https://aev.example", source) or {})
    assert found is not None
    listener, fields = found
    return listeners.delivered_finding(
        fields, provider="openaev", trigger_path=listener.trigger_path, subject_kind=listener.subject_kind
    )


@pytest.mark.parametrize("kind", ["text", "number", "port", "portscan", "ipv4"])
def test_a_note_is_no_exposure_finding(kind: str) -> None:
    assert _stored(kind, "10.0.0.1") is None


def test_a_cve_and_a_misconfiguration_are() -> None:
    cve = _stored("cve", CVE)
    assert cve is not None and (cve.finding_key, cve.external_id, cve.asset_key) == (CVE, "f1", "SRV-1")
    weak = _stored("vulnerability", "SMB signing not required")
    assert weak is not None and (weak.finding_key, weak.external_id) == ("id:f1", "f1")


def test_a_passive_observation_is_none() -> None:
    assert _stored("cve", CVE, finding_observation="PASSIVE") is None
    assert _stored("vulnerability", "Old TLS", source="openaev_shodan") is None


def test_a_weakness_on_no_host_is_none_and_one_on_a_host_with_no_asset_is() -> None:
    assert _stored("cve", CVE, finding_assets=[], finding_inject_id="i") is None
    assert _stored("cve", CVE, finding_assets=[]) is None
    row = _stored("cve", CVE, finding_assets=[], finding_location={"target_name": "srv.example.com"})
    assert row is not None and (row.asset_key, row.finding_key) == ("srv.example.com", CVE)


def test_a_finding_naming_several_cves_keeps_its_own_id() -> None:
    row = _stored("vulnerability", f"{CVE} and CVE-2024-1234")
    assert row is not None and row.finding_key == "id:f1"


def test_the_cve_of_an_asset_name_is_not_the_finding_s() -> None:
    assert ef.named_cve(f"Weak cipher on lab-{CVE}", [f"lab-{CVE}"]) == ""


def test_another_source_is_not_judged_on_the_openaev_classes() -> None:
    fields = {"external_id": "x", "ref": "h", "label": "l", "evidence": {"resource_type": "finding"}}
    assert ef.from_signal_fields(fields, asset_key="h", trigger_path="new_exposure", provider="aikido") is not None


# ── the state of a source ─────────────────────────────────────────────────


def _bound(run_error: str, *, connected: bool = True) -> sources.BoundSources:
    bound = sources.BoundSources([("defender", "sync")] if connected else [])
    if run_error:
        run = {"error": run_error, "finished_at": "2026-12-30T04:00:00+00:00"}
        bound.read_errors = {"defender": [source_status.read_error_detail("i-1", run, told=True)]}
    return bound


def _defender(bound: sources.BoundSources) -> dict[str, Any]:
    return next(s for s in sources.path_sources("new_vulnerability", bound) if s["key"] == "defender:sync")


def test_a_refused_read_is_the_source_s_error_until_one_succeeds() -> None:
    refused = "Defender refused the read (HTTP 403): grant the permission Vulnerability.Read.All"
    source = _defender(_bound(refused))
    assert (source["error_count"], source["errors"][0]["reason_code"]) == (1, "read_failed")
    assert "Vulnerability.Read.All" in source["errors"][0]["reason_params"]["error"]
    assert sources.path_status([source]) == "error"
    healthy = _defender(_bound(""))
    assert (healthy["error_count"], healthy["errors"], sources.path_status([healthy])) == (0, [], "enabled")


def test_an_error_is_not_said_on_a_source_taken_off_or_not_connected() -> None:
    bound = _bound("HTTP 403")
    bound.excluded_integrations = {"defender:sync": {"i-1"}}
    assert _defender(bound)["error_count"] == 0
    gone = _defender(_bound("HTTP 403", connected=False))
    assert (gone["error_count"], sources.path_status([gone])) == (0, "not_connected")


def test_who_cannot_open_the_integration_is_not_told_its_error() -> None:
    detail = source_status.read_error_detail("i-1", {"error": "acme/private refused"}, told=False)
    assert detail["reason_code"] == "read_failed_untold" and "acme" not in str(detail)
    assert detail["fix_route"] == "/ctem/signals", "no link to a page they cannot use"


def test_the_sources_tab_says_a_failed_read() -> None:
    assert added.source_state(False, "connected", read_failed=True) == "error"
    assert added.source_state(True, "connected", read_failed=True) == "paused"
    assert added.source_state(False, "pending", read_failed=True) == "not_connected"


async def test_crowdstrike_names_the_scope_it_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations import http
    from app.integrations.providers import crowdstrike as package

    async def token(*_a: Any, **_k: Any) -> Any:
        return "bearer", ""

    async def refuse(*_a: Any, **_k: Any) -> Any:
        return None, http.format_access_denied("CrowdStrike Falcon", "read the vulnerabilities")

    monkeypatch.setattr(package, "request_falcon_token", token)
    monkeypatch.setattr(http, "safe_request", refuse)
    read = await crowdstrike.read_crowdstrike("https://api.crowdstrike.com||id||secret", client=SimpleNamespace())
    assert "Spotlight Vulnerabilities (Read)" in read.error and "403" in read.error
