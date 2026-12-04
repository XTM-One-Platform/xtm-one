"""#3078: a finding element fills the fields OpenAEV validates.

OpenAEV (StructuredOutputUtils.buildStructuredJsonNode) fills an object
finding field only from the regex groups named after it, and the processor's
validate drops a match missing a required field. A ``cve`` element whose only
group is named ``cve`` therefore records no finding, and
InjectExpectationService.matchesVulnerabilityExpectations scores the host
"Not vulnerable". The tool refuses such an element at write time.
"""

from __future__ import annotations

import re
from typing import Any

from app.integrations.providers.openaev._common import (
    _expand_findings,
    _normalize_output_parsers,
)

# The exact output of the Chrome/Edge check on the vulnerable host of the case.
_VULNERABLE_OUTPUT = (
    "CHROME=156.0.8078.79 STATUS=VULNERABLE\nFINDING CVE-2026-125350 CHROME=156.0.8078.79\nRESULT=VULNERABLE\n"
)


def _cve_body(rule: str, groups: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "payload_output_parsers": [
            {
                "output_parser_mode": "STDOUT",
                "output_parser_type": "REGEX",
                "output_parser_contract_output_elements": [
                    {
                        "contract_output_element_type": "cve",
                        "contract_output_element_rule": rule,
                        "contract_output_element_key": "cve",
                        "contract_output_element_is_finding": True,
                        "contract_output_element_regex_groups": groups,
                    }
                ],
            }
        ]
    }


def test_cve_group_named_after_the_type_is_refused() -> None:
    # The parser the case stored: it matches the line, but its only group fills
    # no field OpenAEV knows, so OpenAEV dropped the match.
    rule = "FINDING (CVE-2026-125350)"
    assert re.search(rule, _VULNERABLE_OUTPUT)
    body = _cve_body(rule, [{"regex_group_field": "cve", "regex_group_index_values": "$1$"}])
    err = _normalize_output_parsers(body)
    assert err is not None
    assert "'cve'" in err
    assert "id, host and severity" in err


def test_cve_finding_missing_host_and_severity_is_refused() -> None:
    parsers, err = _expand_findings([{"type": "cve", "regex": "FINDING (CVE-2026-125350)", "fields": {"id": 1}}])
    assert parsers == []
    assert "findings[0]" in err
    assert "host" in err and "severity" in err


def test_cve_finding_with_id_host_and_severity_is_accepted_and_fills_every_field() -> None:
    output = _VULNERABLE_OUTPUT + "FINDING CVE-2026-125350 HOST=desktop-365p3bm SEVERITY=high\n"
    rule = r"FINDING (CVE-\S+) HOST=(\S+) SEVERITY=(\w+)"
    parsers, err = _expand_findings([{"type": "cve", "regex": rule, "fields": {"id": 1, "host": 2, "severity": 3}}])
    assert err == ""
    body = {"payload_output_parsers": parsers}
    assert _normalize_output_parsers(body) is None
    element = body["payload_output_parsers"][0]["output_parser_contract_output_elements"][0]
    # Mirror OpenAEV: each field takes the group named after it; validate needs
    # id, host and severity non-null.
    match = re.search(element["contract_output_element_rule"], output)
    assert match is not None
    values = {
        g["regex_group_field"]: match.group(int(g["regex_group_index_values"].strip("$")))
        for g in element["contract_output_element_regex_groups"]
    }
    assert values == {"id": "CVE-2026-125350", "host": "desktop-365p3bm", "severity": "high"}


def test_group_field_case_is_rewritten_to_the_openaev_key() -> None:
    body = _cve_body(
        r"(CVE-\S+) (\S+) (\w+)",
        [
            {"regex_group_field": "ID", "regex_group_index_values": "$1$"},
            {"regex_group_field": "Host", "regex_group_index_values": "$2$"},
            {"regex_group_field": "severity", "regex_group_index_values": "$3$"},
        ],
    )
    assert _normalize_output_parsers(body) is None
    groups = body["payload_output_parsers"][0]["output_parser_contract_output_elements"][0][
        "contract_output_element_regex_groups"
    ]
    assert [g["regex_group_field"] for g in groups] == ["id", "host", "severity"]


def test_credentials_accept_hash_instead_of_password() -> None:
    parsers, err = _expand_findings(
        [{"type": "credentials", "regex": r"(\S+):(\S+)", "fields": {"username": 1, "hash": 2}}]
    )
    assert err == ""
    parsers, err = _expand_findings([{"type": "credentials", "regex": r"(\S+):(\S+)", "fields": {"username": 1}}])
    assert parsers == []
    assert "password or hash" in err


def test_non_finding_element_keeps_any_group_name() -> None:
    body = _cve_body("(CVE-\\S+)", [{"regex_group_field": "cve", "regex_group_index_values": "$1$"}])
    body["payload_output_parsers"][0]["output_parser_contract_output_elements"][0][
        "contract_output_element_is_finding"
    ] = False
    assert _normalize_output_parsers(body) is None
