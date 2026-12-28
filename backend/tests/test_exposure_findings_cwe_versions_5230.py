# SPDX-License-Identifier: Apache-2.0

"""#5230 #5232: a finding keeps its CWE ids, and the OpenCRQ push sends the CWE and the versions only when the
connected OpenCRQ's manifest names them (opencrq#788), the body byte-identical to before otherwise."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencrq.procedure_manifest import parse_manifest
from app.integrations.providers.snyk import signals as snyk
from app.services import ctem_signal_listeners as listeners
from app.services import exposure_distribution_opencrq as ev
from app.services import exposure_findings as ef
from app.services.inventory import outbound_opencrq as out

SA = "0193a8f2-0000-7000-8000-000000000001"
REPO_KEY = "github.com:repository:42"
ASSETS: dict[str, list[dict[str, Any]]] = {
    "a-repo": [{"name": "acme/api", "category": "source_code", "cloud_resource_id": REPO_KEY, "source": "github"}],
}
NEW_INPUTS = ("cwes", "installedVersion", "fixedVersion", "fixAvailable")


def finding(fid: str, key: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": fid,
        "source_provider": "github",
        "asset_key": REPO_KEY,
        "finding_key": key,
        "state": "open",
        "severity": "high",
        "last_seen_at": "2026-12-10T10:00:00+00:00",
        "source_link": "https://github.com/acme/api/security/dependabot/1",
        "identity_keys": [],
        **extra,
    }


def _manifest(*names: str) -> Any:
    props: dict[str, Any] = {"source": {"type": "string"}, "cveId": {"type": "string"}}
    for name in names:
        props[name] = {}
    evidence_input = {
        "type": "object",
        "properties": {"findings": {"type": "array", "items": {"type": "object", "properties": props}}},
    }
    return parse_manifest(
        {
            "formatVersion": 1,
            "procedures": [
                {"path": ev.EVIDENCE_PROCEDURE, "type": "mutation", "input": evidence_input},
                {"path": ev.EVIDENCE_WITHDRAW_PROCEDURE, "type": "mutation", "input": None},
                {
                    "path": out.PUSH_PROCEDURE,
                    "type": "mutation",
                    "input": {
                        "type": "object",
                        "properties": {
                            "assets": {"type": "array", "items": {"type": "object", "properties": {"sameAs": {}}}}
                        },
                    },
                },
                {"path": out.WITHDRAW_PROCEDURE, "type": "mutation", "input": None},
            ],
        }
    )


FULL = finding(
    "f1",
    "CVE-2026-1001",
    cwes=["CWE-79", "CWE-89"],
    installed_version="4.17.20",
    fixed_version="4.17.21",
    fix_available=True,
)


def _body(row: dict[str, Any], inputs: frozenset[str]) -> dict[str, Any]:
    plan = ev.plan_evidence([row], ev.asset_key_index(ASSETS), {"a-repo": SA}, {}, inputs=inputs)
    assert len(plan.push) == 1
    return plan.push[0][2]


def test_a_manifest_without_the_fields_keeps_the_push_body_of_today() -> None:
    """(a) The body sent to an OpenCRQ whose manifest names none of the #788 inputs is the one sent before."""
    inputs = ev.evidence_inputs(_manifest())
    assert inputs == frozenset()
    body = _body(FULL, inputs)
    assert json.dumps(body, sort_keys=True) == json.dumps(
        {
            "source": "github",
            "externalId": "f1",
            "asset": {"supportingAssetId": SA},
            "cveId": "CVE-2026-1001",
            "status": "open",
            "observedAt": "2026-12-10T10:00:00+00:00",
            "severity": "high",
            "externalReference": "https://github.com/acme/api/security/dependabot/1",
            "readsVersion": True,
        },
        sort_keys=True,
    )
    assert not set(NEW_INPUTS) & set(body)
    # The weakness alone keeps the weakness body of #5062.
    assert ev.evidence_inputs(_manifest("weakness")) == frozenset({ev.WEAKNESS_INPUT})


def test_a_manifest_with_the_fields_sends_them_under_the_opencrq_names() -> None:
    """(b) Each input the manifest names is sent with the opencrq#788 name."""
    inputs = ev.evidence_inputs(_manifest("weakness", *NEW_INPUTS))
    assert inputs == frozenset({"weakness", *NEW_INPUTS})
    body = _body(FULL, inputs)
    assert body["cwes"] == ["CWE-79", "CWE-89"]
    assert body["installedVersion"] == "4.17.20"
    assert body["fixedVersion"] == "4.17.21"
    assert body["fixAvailable"] is True
    # An unknown value is stated as unknown: OpenCRQ reads an input left out as cleared.
    bare = _body(finding("f2", "CVE-2026-1002"), inputs)
    assert (bare["cwes"], bare["installedVersion"], bare["fixedVersion"], bare["fixAvailable"]) == (
        [],
        None,
        None,
        None,
    )
    # Only the inputs named: a manifest with the CWE alone gets the CWE alone.
    only_cwes = _body(FULL, ev.evidence_inputs(_manifest("cwes")))
    assert only_cwes["cwes"] == ["CWE-79", "CWE-89"] and not {"installedVersion", "fixedVersion", "fixAvailable"} & set(
        only_cwes
    )


def test_a_defender_recommended_update_is_never_sent_as_the_fixed_version() -> None:
    """(c) Defender's fixed version is a sentence: no fixedVersion, the fix flag the source gave still sent."""
    inputs = ev.evidence_inputs(_manifest(*NEW_INPUTS))
    defender = finding(
        "f3",
        "CVE-2026-1003",
        source_provider="defender",
        installed_version="121.0.2277.128",
        fixed_version="Update Microsoft Edge to 122.0.2365.52",
        fix_available=True,
    )
    body = _body(defender, inputs)
    assert body["fixedVersion"] is None
    assert body["fixAvailable"] is True and body["installedVersion"] == "121.0.2277.128"
    for version in ("1.2.3", "v2.0.0-rc1", "1:2.3-4ubuntu1", "4.17.21"):
        assert ev.pushed_fixed_version({"fixed_version": version}) == version
    for text in ("Update Microsoft Edge to 122", "", "latest", "x" * 300):
        assert ev.pushed_fixed_version({"fixed_version": text}) is None


def test_cwe_ids_read_every_source_form() -> None:
    assert ef.cwe_ids(["CWE-89", "cwe-079", "CWE-89", "nope"]) == ("CWE-89", "CWE-79")
    assert ef.cwe_ids(["external/cwe/cwe-089", "security", "external/cwe/cwe-564"]) == ("CWE-89", "CWE-564")
    assert ef.cwe_ids([{"cwe_id": "CWE-1321", "name": "Prototype pollution"}]) == ("CWE-1321",)
    assert ef.cwe_ids(None) == () and ef.cwe_ids("CWE-20") == ("CWE-20",)
    assert len(ef.cwe_ids([f"CWE-{n}" for n in range(1, 30)])) == ef.CWES_MAX


def test_snyk_cwes_reach_the_finding() -> None:
    """(d) Snyk: the issue's CWE problems."""
    fields = snyk.issue_signal_fields(
        {
            "external_id": "org:issue-1",
            "package": "lodash",
            "version": "4.17.20",
            "fixed_version": "4.17.21",
            "repository": "acme/api",
            "cwes": ["CWE-1321"],
        }
    )
    assert fields is not None and fields["evidence"]["cwes"] == ["CWE-1321"]
    row = ef.from_signal_fields(fields, asset_key="acme/api", trigger_path="new_vulnerability")
    assert row is not None and row.cwes == ("CWE-1321",) and row.values()["cwes"] == ["CWE-1321"]


def test_code_scanning_rule_tags_reach_the_finding() -> None:
    """(d) GitHub code scanning: the rule's ``external/cwe/cwe-NNN`` tags."""
    fields = listeners._code_scanning_signal(
        {
            "action": "created",
            "alert": {
                "number": 7,
                "html_url": "https://github.com/acme/api/security/code-scanning/7",
                "rule": {
                    "id": "js/sql-injection",
                    "description": "Database query built from user-controlled sources",
                    "security_severity_level": "high",
                    "tags": ["security", "external/cwe/cwe-089", "external/cwe/cwe-564"],
                },
                "tool": {"name": "CodeQL"},
                "most_recent_instance": {"location": {"path": "src/db.ts"}},
            },
            "repository": {"id": 42, "full_name": "acme/api"},
        }
    )
    assert fields is not None and fields["evidence"]["cwes"] == ["CWE-89", "CWE-564"]
    row = ef.from_signal_fields(fields, asset_key="acme/api", trigger_path="new_vulnerability")
    assert row is not None and row.cwes == ("CWE-89", "CWE-564")


def test_dependabot_advisory_cwes_reach_the_finding() -> None:
    """(d) Dependabot: the advisory's ``cwes`` list."""
    row = SimpleNamespace(trigger_path="new_vulnerability")
    fields = listeners._dependabot_signal(
        row,  # type: ignore[arg-type]
        {
            "action": "created",
            "alert": {
                "number": 3,
                "html_url": "https://github.com/acme/api/security/dependabot/3",
                "dependency": {"package": {"name": "lodash", "ecosystem": "npm"}, "manifest_path": "package.json"},
                "security_advisory": {
                    "ghsa_id": "GHSA-xxxx-yyyy-zzzz",
                    "cve_id": "CVE-2026-1001",
                    "summary": "Prototype pollution",
                    "severity": "high",
                    "cwes": [{"cwe_id": "CWE-1321", "name": "Prototype pollution"}],
                },
                "security_vulnerability": {"first_patched_version": {"identifier": "4.17.21"}},
            },
            "repository": {"id": 42, "full_name": "acme/api"},
        },
    )
    assert fields is not None and fields["evidence"]["cwes"] == ["CWE-1321"]


def test_a_source_without_cwe_keeps_none() -> None:
    row = ef.from_signal_fields(
        {"external_id": "x", "ref": "CVE-2026-1", "evidence": {"cve_id": "CVE-2026-1"}},
        asset_key="host-1",
        trigger_path="new_vulnerability",
    )
    assert row is not None and row.cwes == () and row.values()["cwes"] is None


@pytest.mark.asyncio
async def test_served_features_answers_the_inputs_the_manifest_names(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.opencrq import procedure_manifest as pm

    async def read(_base: str, _headers: Any) -> Any:
        return _manifest("weakness", "cwes", "fixAvailable")

    monkeypatch.setattr(pm, "read_manifest", read)
    assert await out.served_features("https://crq.example", {}) == (
        True,
        True,
        frozenset({"weakness", "cwes", "fixAvailable"}),
        frozenset(),
    )
