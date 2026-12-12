"""The field changes an agent writes to the organization profile (update_organization_context, #5187).

The proposals flow of #9484 was removed with #5187; the validation it used
stays in ``services/organization_profile_changes.py``: every value is
checked against the organization's contract and normalised, a value already
set is a conflict, a row field names the row tool. No database: the pure
functions.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import organization_profile_changes as proposals

PRIMARY = SimpleNamespace(role="primary")
TRACKED = SimpleNamespace(role="tracked")


def test_a_field_change_is_validated_and_normalised():
    kept = proposals.validate_field_changes(
        PRIMARY,
        {},
        [{"field": "regions", "value": ["fr", "DE", "fr"], "basis": "we operate in France and Germany"}],
    )
    assert kept == [
        {
            "field": "regions",
            "value": ["FR", "DE"],
            "basis": "we operate in France and Germany",
            "current": [],
            "conflict": False,
        }
    ]


def test_a_value_already_set_is_a_conflict():
    kept = proposals.validate_field_changes(PRIMARY, {"sector": "Retail"}, [{"field": "sector", "value": "Finance"}])
    assert kept[0]["conflict"] is True
    assert kept[0]["current"] == "Retail"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ([], "at least one"),
        ([{"field": "favourite_colour", "value": "blue"}], "not a field"),
        ([{"field": "currency", "value": "EURO"}], "currency"),
        ([{"field": "sector", "value": "A"}, {"field": "sector", "value": "B"}], "twice"),
        ([{"field": "sector", "value": ""}], "empty"),
        ([{"field": "sector", "value": "Retail"}], "already"),
    ],
)
def test_a_bad_change_is_refused_with_its_reason(changes, message):
    with pytest.raises(proposals.ProfileChangeError, match=message):
        proposals.validate_field_changes(PRIMARY, {"sector": "Retail"}, changes)


def test_too_many_changes_are_refused():
    changes = [{"field": "sector", "value": str(i)} for i in range(proposals.MAX_CHANGES + 1)]
    with pytest.raises(proposals.ProfileChangeError, match="At most"):
        proposals.validate_field_changes(PRIMARY, {}, changes)


def test_a_tracked_organization_has_its_own_contract():
    kept = proposals.validate_field_changes(TRACKED, {}, [{"field": "sector", "value": "Cloud"}])
    assert kept[0]["value"] == "Cloud"
    with pytest.raises(proposals.ProfileChangeError, match="not a field"):
        proposals.validate_field_changes(TRACKED, {}, [{"field": "software", "value": []}])


def test_the_outside_lens_settings_are_fields_of_the_primary_profile_only():
    """CTEM-26: an agent can scope and enable the outside lens (owned domains, ranges, the pass)."""
    kept = proposals.validate_field_changes(
        PRIMARY,
        {},
        [
            {"field": "owned_domains", "value": ["example.com"]},
            {"field": "address_ranges", "value": ["203.0.113.7", "198.51.100.0/24"]},
            {"field": "attack_surface", "value": {"enabled": True, "integration": "shodan-1"}},
        ],
    )
    values = {entry["field"]: entry["value"] for entry in kept}
    assert values["owned_domains"] == ["example.com"]
    assert values["address_ranges"] == ["203.0.113.7/32", "198.51.100.0/24"]
    assert values["attack_surface"]["enabled"] is True
    assert values["attack_surface"]["integration"] == "shodan-1"
    assert values["attack_surface"]["cadence_hours"] == 24
    for path in proposals.PROPOSABLE_EXPOSURE_PATHS:
        assert path not in proposals._contract_paths("tracked")


def test_an_agent_can_set_the_evidence_health_pass_of_the_primary_profile() -> None:
    """#2196: the OpenCRQ evidence health opt-in is writable by an agent, validated by its model."""
    kept = proposals.validate_field_changes(
        PRIMARY, {}, [{"field": "evidence_health", "value": {"enabled": True, "max_age_days": 60}}]
    )
    value = kept[0]["value"]
    assert value["enabled"] is True
    assert value["max_age_days"] == 60
    assert value["cadence_hours"] == 24
    assert "evidence_health" not in proposals._contract_paths("tracked")
    with pytest.raises(proposals.ProfileChangeError, match="evidence_health"):
        proposals.validate_field_changes(
            PRIMARY, {}, [{"field": "evidence_health", "value": {"enabled": True, "max_age_days": 0}}]
        )


def test_enterprise_knowledge_is_a_field_an_agent_can_change_on_the_primary_profile() -> None:
    """#1691: update/propose link the procedure knowledge bases as the Settings form does."""
    link = {"knowledge_base_id": "8a0b3c1e-0000-4000-8000-000000000001", "label": "SOPs", "kind": "sop"}
    kept = proposals.validate_field_changes(PRIMARY, {}, [{"field": "enterprise_knowledge", "value": [link]}])
    assert kept[0]["value"] == [link]
    assert "enterprise_knowledge" not in proposals._contract_paths("tracked")
    with pytest.raises(proposals.ProfileChangeError, match="enterprise_knowledge"):
        proposals.validate_field_changes(
            PRIMARY, {}, [{"field": "enterprise_knowledge", "value": [{**link, "kind": "novel"}]}]
        )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"field": "address_ranges", "value": ["10.0.0.0/33"]}, "not an IP address or CIDR block"),
        ({"field": "attack_surface", "value": {"enabled": True, "cadence_hours": 0}}, "attack_surface"),
        ({"field": "attack_surface", "value": {"enabled": True, "colour": "red"}}, "attack_surface"),
    ],
)
def test_a_bad_outside_lens_setting_is_refused_with_its_reason(change, message):
    with pytest.raises(proposals.ProfileChangeError, match=message):
        proposals.validate_field_changes(PRIMARY, {}, [change])
