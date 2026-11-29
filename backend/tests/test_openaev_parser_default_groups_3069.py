"""#3069: every OpenAEV finding element carries a regex group.

OpenAEV (StructuredOutputUtils.buildStructuredJsonNode / extractValues) keeps a
regex match only through the element's regex groups: an element with none
records no finding, whatever the output. The tool defaults the group of a
single-value type and refuses a multi-field type without its fields.
"""

from __future__ import annotations

from app.integrations.providers.openaev._common import (
    _expand_findings,
    _normalize_output_parsers,
)


def _element(parsers: list[dict]) -> dict:
    return parsers[0]["output_parser_contract_output_elements"][0]


def test_text_finding_without_fields_gets_group_one():
    parsers, err = _expand_findings([{"type": "text", "regex": r"(RESULT=\w+)"}])
    assert err == ""
    element = _element(parsers)
    assert element["contract_output_element_rule"] == r"(RESULT=\w+)"
    assert element["contract_output_element_regex_groups"] == [
        {"regex_group_field": "text", "regex_group_index_values": "$1$"}
    ]
    assert _normalize_output_parsers({"action_output_parsers": parsers}) is None


def test_rule_without_capturing_group_is_wrapped():
    parsers, err = _expand_findings([{"type": "text", "regex": "RESULT=(?:VULNERABLE|NOT_VULNERABLE)"}])
    assert err == ""
    element = _element(parsers)
    assert element["contract_output_element_rule"] == "(RESULT=(?:VULNERABLE|NOT_VULNERABLE))"
    assert element["contract_output_element_regex_groups"][0]["regex_group_index_values"] == "$1$"


def test_single_field_object_type_defaults_its_field():
    parsers, err = _expand_findings([{"type": "username", "regex": r"user=(\w+)"}])
    assert err == ""
    assert _element(parsers)["contract_output_element_regex_groups"] == [
        {"regex_group_field": "username", "regex_group_index_values": "$1$"}
    ]


def test_multi_field_object_type_without_fields_is_refused():
    parsers, err = _expand_findings([{"type": "credentials", "regex": "([^:]+):(.+)"}])
    assert parsers == []
    assert "findings[0]" in err
    assert "credentials" in err
    assert '"username": 1' in err

    parsers, err = _expand_findings([{"type": "cve", "regex": r"(CVE-\d{4}-\d+)"}])
    assert parsers == []
    assert "id, host and severity" in err


def test_explicit_fields_are_kept_unchanged():
    parsers, err = _expand_findings(
        [{"type": "credentials", "regex": "([^:]+):(.+)", "fields": {"username": 1, "password": 2}}]
    )
    assert err == ""
    groups = _element(parsers)["contract_output_element_regex_groups"]
    assert [g["regex_group_field"] for g in groups] == ["username", "password"]


def test_hand_built_element_without_groups_is_completed_by_the_normalizer():
    body = {
        "payload_output_parsers": [
            {
                "output_parser_mode": "STDOUT",
                "output_parser_type": "REGEX",
                "output_parser_contract_output_elements": [
                    {
                        "contract_output_element_type": "text",
                        "contract_output_element_rule": "RESULT=\\w+",
                        "contract_output_element_key": "result",
                        "contract_output_element_is_finding": True,
                        "contract_output_element_regex_groups": [],
                    }
                ],
            }
        ]
    }
    assert _normalize_output_parsers(body) is None
    element = body["payload_output_parsers"][0]["output_parser_contract_output_elements"][0]
    assert element["contract_output_element_rule"] == "(RESULT=\\w+)"
    assert element["contract_output_element_regex_groups"] == [
        {"regex_group_field": "result", "regex_group_index_values": "$1$"}
    ]


def test_stored_multi_field_element_without_groups_passes_the_normalizer():
    # A fork or an update carries the source action's stored parsers through the
    # normalizer; only a caller-authored findings entry is refused.
    body = {
        "action_output_parsers": [
            {
                "output_parser_contract_output_elements": [
                    {
                        "contract_output_element_type": "portscan",
                        "contract_output_element_rule": r"(\S+):(\d+) (\w+)",
                    }
                ],
            }
        ]
    }
    assert _normalize_output_parsers(body) is None
    element = body["action_output_parsers"][0]["output_parser_contract_output_elements"][0]
    assert "contract_output_element_regex_groups" not in element


def test_non_finding_element_is_left_alone():
    body = {
        "action_output_parsers": [
            {
                "output_parser_contract_output_elements": [
                    {
                        "contract_output_element_type": "credentials",
                        "contract_output_element_rule": r"(\S+)",
                        "contract_output_element_is_finding": False,
                    }
                ],
            }
        ]
    }
    assert _normalize_output_parsers(body) is None
    element = body["action_output_parsers"][0]["output_parser_contract_output_elements"][0]
    assert "contract_output_element_regex_groups" not in element


def test_flat_legacy_parser_without_fields_gets_a_group():
    body = {"action_output_parsers": [{"output_parser_regex": r"ip=(\S+)", "contract_output_element_type": "ipv4"}]}
    assert _normalize_output_parsers(body) is None
    element = body["action_output_parsers"][0]["output_parser_contract_output_elements"][0]
    assert element["contract_output_element_regex_groups"][0]["regex_group_index_values"] == "$1$"
