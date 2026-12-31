# SPDX-License-Identifier: Apache-2.0

"""#5951: a finding keeps its source's description (Wiz, GitHub code scanning, Dependabot, Snyk), and the OpenCRQ
push sends ``description`` on every item and ``name`` on a weakness item only when the connected OpenCRQ's
manifest names them, the body byte-identical to before otherwise. Spec: Stéphane Cayssials (@scayssials)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from app.integrations.providers.github import deliveries as github
from app.integrations.providers.opencrq.procedure_manifest import parse_manifest
from app.integrations.providers.snyk import signals as snyk
from app.integrations.providers.wiz import deliveries as wiz
from app.integrations.providers.wiz import signals as wiz_findings
from app.services import exposure_distribution_opencrq as ev
from app.services import exposure_findings as ef
from app.services.inventory import outbound_opencrq as out

SA = "0193a8f2-0000-7000-8000-000000000001"
REPO_KEY = "github.com:repository:42"
ASSETS: dict[str, list[dict[str, Any]]] = {
    "a-repo": [{"name": "acme/api", "category": "source_code", "cloud_resource_id": REPO_KEY, "source": "github"}],
}
RULE_TEXT = "Database query built from user-controlled sources"
RULE_HELP = "Building a SQL query from user input lets an attacker change its meaning."


def _manifest(*names: str, wrapper_names: tuple[str, ...] = ()) -> Any:
    props: dict[str, Any] = {"source": {"type": "string"}, "cveId": {"type": "string"}}
    for name in names:
        props[name] = {}
    top: dict[str, Any] = {"findings": {"type": "array", "items": {"type": "object", "properties": props}}}
    for name in wrapper_names:
        top[name] = {}
    return parse_manifest(
        {
            "formatVersion": 1,
            "procedures": [
                {"path": ev.EVIDENCE_PROCEDURE, "type": "mutation", "input": {"type": "object", "properties": top}},
                {"path": ev.EVIDENCE_WITHDRAW_PROCEDURE, "type": "mutation", "input": None},
                {"path": out.PUSH_PROCEDURE, "type": "mutation", "input": None},
                {"path": out.WITHDRAW_PROCEDURE, "type": "mutation", "input": None},
            ],
        }
    )


def _code_scanning_payload(description: str = RULE_TEXT, **rule: Any) -> dict[str, Any]:
    return {
        "action": "created",
        "alert": {
            "number": 7,
            "html_url": "https://github.com/acme/api/security/code-scanning/7",
            "rule": {"id": "js/sql-injection", "description": description, "security_severity_level": "high", **rule},
            "tool": {"name": "CodeQL"},
            "most_recent_instance": {"location": {"path": "src/db.ts"}},
        },
        "repository": {"id": 42, "full_name": "acme/api"},
    }


def _stored(row: ef.FindingRow, fid: str = "f1") -> dict[str, Any]:
    """The :func:`exposure_findings.to_dict` row the stored *row* reads back as."""
    values = row.values()
    return ef.to_dict(
        SimpleNamespace(
            id=fid,
            source_provider="github",
            source_kind="listener",
            integration_id="",
            state="open",
            first_seen_at=None,
            last_seen_at=None,
            fixed_at=None,
            last_used_at=None,
            **values,
        )
    )


def _body(row: dict[str, Any], inputs: frozenset[str]) -> dict[str, Any]:
    plan = ev.plan_evidence([row], ev.asset_key_index(ASSETS), {"a-repo": SA}, {}, inputs=inputs)
    assert len(plan.push) == 1, plan.skipped
    return plan.push[0][2]


# -- the description kept per source -------------------------------------------------------------------------------


def test_code_scanning_keeps_the_rule_help_as_its_description() -> None:
    fields = github.code_scanning_signal(_code_scanning_payload(full_description=RULE_HELP))
    assert fields is not None and fields["description"] == RULE_HELP
    assert "description" not in fields["evidence"]  # the case evidence is unchanged
    row = ef.from_signal_fields(fields, asset_key=REPO_KEY, trigger_path="new_vulnerability")
    assert row is not None and row.description == RULE_HELP and row.values()["description"] == RULE_HELP
    # Without a long help, the rule's short description is the description.
    short = github.code_scanning_signal(_code_scanning_payload())
    assert short is not None and short["description"] == RULE_TEXT


def test_wiz_issue_and_vulnerability_keep_their_description() -> None:
    row = SimpleNamespace(trigger_path="misconfiguration", object_types=("issue",))
    rule: dict[str, Any] = {"id": "1f0c2d3e-0000-4000-8000-000000000000", "name": "S3 bucket is public"}
    body: dict[str, Any] = {
        "id": "wiz-issue-1",
        "severity": "HIGH",
        "sourceRule": rule,
        "description": "The bucket grants read access to everyone.",
    }
    issue: dict[str, Any] = {
        "issue": body,
        "resource": {"id": "arn:aws:s3:::acme", "name": "acme"},
        "trigger": {"type": "Created"},
    }
    fields = wiz.signal(row, issue)  # type: ignore[arg-type]
    assert fields is not None and fields["description"] == "The bucket grants read access to everyone."
    # The rule's description stands in when the issue carries none.
    body.pop("description")
    rule["description"] = "Public S3 buckets expose their objects."
    assert wiz.description(body) == "Public S3 buckets expose their objects."
    assert wiz.description({"name": "x"}) == ""
    # A Wiz vulnerability finding read by the sync keeps its CVE description.
    node = {
        "id": "vf-1",
        "name": "CVE-2026-1001",
        "CVEDescription": "A heap overflow in libfoo.",
        "vulnerableAsset": {},
    }
    signal = wiz_findings.finding_signal(node)
    assert signal is not None and signal["description"] == "A heap overflow in libfoo."


def test_dependabot_and_snyk_keep_their_description() -> None:
    row = SimpleNamespace(trigger_path="new_vulnerability")
    fields = github.dependabot_signal(
        row,  # type: ignore[arg-type]
        {
            "action": "created",
            "alert": {
                "number": 3,
                "dependency": {"package": {"name": "lodash", "ecosystem": "npm"}},
                "security_advisory": {
                    "ghsa_id": "GHSA-xxxx-yyyy-zzzz",
                    "cve_id": "CVE-2026-1001",
                    "summary": "Prototype pollution",
                    "description": "lodash merges untrusted keys into Object.prototype.",
                },
            },
            "repository": {"id": 42, "full_name": "acme/api"},
        },
    )
    assert fields is not None and fields["description"] == "lodash merges untrusted keys into Object.prototype."
    snyk_fields = snyk.issue_signal_fields(
        {"external_id": "org:issue-1", "package": "lodash", "repository": "acme/api", "description": "Snyk text."}
    )
    assert snyk_fields is not None and snyk_fields["description"] == "Snyk text."


def test_a_source_without_description_keeps_none() -> None:
    row = ef.from_signal_fields(
        {"external_id": "x", "ref": "CVE-2026-1", "evidence": {"cve_id": "CVE-2026-1"}},
        asset_key="host-1",
        trigger_path="new_vulnerability",
    )
    assert row is not None and row.description == "" and row.values()["description"] is None
    long_text = "x" * (ef.DESCRIPTION_MAX + 50)
    cut = ef.from_signal_fields(
        {"external_id": "x", "ref": "CVE-2026-1", "description": long_text, "evidence": {"cve_id": "CVE-2026-1"}},
        asset_key="host-1",
        trigger_path="new_vulnerability",
    )
    assert cut is not None and len(cut.description) == ef.DESCRIPTION_MAX


# -- the OpenCRQ push ----------------------------------------------------------------------------------------------


def _weakness_finding() -> dict[str, Any]:
    fields = github.code_scanning_signal(_code_scanning_payload(full_description=RULE_HELP))
    assert fields is not None
    row = ef.from_signal_fields(fields, asset_key=REPO_KEY, trigger_path="new_vulnerability")
    assert row is not None
    return _stored(row)


def _cve_finding(description: str = "") -> dict[str, Any]:
    fields: dict[str, Any] = {"external_id": "d-1", "ref": "CVE-2026-1001", "evidence": {"cve_id": "CVE-2026-1001"}}
    if description:
        fields["description"] = description
    row = ef.from_signal_fields(fields, asset_key=REPO_KEY, trigger_path="new_vulnerability")
    assert row is not None
    return _stored(row, "f2")


def test_a_manifest_naming_name_and_description_sends_them() -> None:
    inputs = ev.evidence_inputs(_manifest("weakness", "name", "description"))
    assert {"name", "description", "weakness"} <= inputs
    weakness = _body(_weakness_finding(), inputs)
    assert weakness["weakness"] == "github: js/sql-injection"  # unchanged
    assert weakness["name"] == RULE_TEXT  # the main value: rule.description
    assert weakness["description"] == RULE_HELP
    cve = _body(_cve_finding("A heap overflow."), inputs)
    assert cve["cveId"] == "CVE-2026-1001" and "name" not in cve and cve["description"] == "A heap overflow."
    # No description from the source: stated null, never left out.
    bare = _body(_cve_finding(), inputs)
    assert "description" in bare and bare["description"] is None


def test_the_name_is_the_title_without_its_asset_suffix() -> None:
    finding = {
        "id": "f3",
        "source_provider": "wiz",
        "asset_key": REPO_KEY,
        "finding_key": "check:1f0c2d3e-0000-4000-8000-000000000000",
        "title": f"S3 bucket is public on {REPO_KEY}",
        "kind": "misconfiguration",
        "identity_keys": [],
        "state": "open",
    }
    assert ev.pushed_name(finding) == "S3 bucket is public"


def test_a_manifest_naming_neither_keeps_the_body_of_today() -> None:
    inputs = ev.evidence_inputs(_manifest("weakness"))
    assert inputs == frozenset({"weakness"})
    body = _body(_weakness_finding(), inputs)
    assert json.dumps(body, sort_keys=True) == json.dumps(
        {
            "source": "github",
            "externalId": "f1",
            "asset": {"supportingAssetId": SA},
            "weakness": "github: js/sql-injection",
            "status": "open",
            "observedAt": None,
            "severity": "high",
            # #7485: the page of the alert GitHub sent.
            "externalReference": "https://github.com/acme/api/security/code-scanning/7",
        },
        sort_keys=True,
    )
    # A wrapper or an asset naming either word is not the finding item: still today's body.
    wrapped = ev.evidence_inputs(_manifest("weakness", wrapper_names=("name", "description")))
    assert not {"name", "description"} & wrapped


def test_a_renamed_rule_sends_the_same_external_id_with_the_new_name() -> None:
    inputs = ev.evidence_inputs(_manifest("weakness", "name", "description"))
    first = _body(_weakness_finding(), inputs)
    fields = github.code_scanning_signal(_code_scanning_payload("SQL query built from user input"))
    assert fields is not None
    row = ef.from_signal_fields(fields, asset_key=REPO_KEY, trigger_path="new_vulnerability")
    assert row is not None
    renamed = _body(_stored(row), inputs)
    assert renamed["externalId"] == first["externalId"] == "f1"
    assert renamed["weakness"] == first["weakness"]
    assert (first["name"], renamed["name"]) == (RULE_TEXT, "SQL query built from user input")
