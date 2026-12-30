# SPDX-License-Identifier: Apache-2.0

"""#7321: a criticality OpenCRQ derives is read, shown as derived, and never sent out or counted as a declared one."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.integrations.providers.opencrq import _common as crq_text
from app.integrations.providers.opencrq import supporting_assets as crq_assets
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.inventory import asset_identity as ident
from app.services.inventory import asset_records as records
from app.services.inventory import outbound_openaev as aev_out
from app.services.inventory import outbound_opencrq as crq_out
from app.services.inventory import outbound_opencti as cti_out
from app.services.inventory.outbound_plan import outbound_row_matches
from app.services.organization import profile as oc

TODAY = date(2026, 12, 30)


def _derived(level: str | None, *names: str, criterion: str = "availability") -> dict[str, Any]:
    if level is None:
        return {"level": None, "criterion": None, "criteria": []}
    origins = [{"primaryAssetId": str(i), "primaryAssetName": n, "roles": []} for i, n in enumerate(names)]
    return {
        "level": level,
        "criterion": criterion,
        "criteria": [
            {"criterion": "integrity", "level": "low", "origins": [{"primaryAssetName": "Not this one"}]},
            {"criterion": criterion, "level": level, "origins": origins},
        ],
    }


def _item(declared: str, derived: Any = "absent", **more: Any) -> dict[str, Any]:
    item = {"id": "a1", "name": "srv-1", "categoryId": "host", "criticality": declared, **more}
    return item if derived == "absent" else {**item, "derivedCriticality": derived}


def _crq(declared: str, derived: Any = "absent", **more: Any) -> dict[str, Any]:
    row = crq_assets.supporting_asset_row(_item(declared, derived, **more))
    assert row is not None
    return records.validate_asset(row)


def _other(source: str, criticality: str, external_id: str = "x1") -> dict[str, Any]:
    return records.validate_asset(
        {"name": "srv-1", "category": "host", "source": source, "external_id": external_id, "criticality": criticality}
    )


def _merged(*rows: dict[str, Any], **kwargs: Any) -> ident.FieldValue:
    return ident.resolve_fields([ident.section_record("assets", r, index=i) for i, r in enumerate(rows)], **kwargs)[
        "criticality"
    ]


# What is read ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declared", "derived", "level", "is_derived"),
    [
        ("unknown", _derived("high", "Payments"), "high", True),
        ("low", _derived("high", "Payments"), "high", True),
        ("very_high", _derived("medium", "Payments"), "very_high", False),
        ("high", _derived("high", "Payments"), "high", False),
        ("low", _derived(None), "low", False),
        ("unknown", None, "unknown", False),
        ("medium", "absent", "medium", False),
        ("unknown", "absent", "unknown", False),
    ],
)
def test_the_row_holds_the_level_opencrq_shows(declared: str, derived: Any, level: str, is_derived: bool) -> None:
    row = _crq(declared, derived)
    assert row["criticality"] == level
    assert (row.get("criticality_derived") is not None) is is_derived
    if is_derived:
        assert row["criticality_derived"] == {
            "declared": declared,
            "criterion": "availability",
            "primary_assets": ["Payments"],
            "primary_assets_total": 1,
        }


def test_the_order_of_the_primary_assets_changes_no_record() -> None:
    assert _crq("unknown", _derived("high", "B", "A")) == _crq("unknown", _derived("high", "A", "B"))
    many = _crq("unknown", _derived("high", *(f"Service {i:02}" for i in range(30))))["criticality_derived"]
    assert (len(many["primary_assets"]), many["primary_assets_total"]) == (crq_assets.MAX_ORIGINS, 30)


def test_the_import_filter_and_the_read_order_use_the_level_shown() -> None:
    item = _item("unknown", _derived("high", "Payments"))
    assert crq_assets.kept(item, {"min_criticality": "high"})
    assert not crq_assets.kept(item, {"min_criticality": "very_high"})
    assert crq_assets.detail_order([{"id": "low", "criticality": "low"}, item]) == ["a1", "low"]


def test_the_agent_tools_say_the_level_and_that_it_is_derived() -> None:
    text = crq_text._fmt_supporting_asset(_item("unknown", _derived("high", "Payments", "Trading", "CRM", "HR")))
    assert (
        "Criticality: high (derived; declared: unknown; from the availability need of CRM, HR, Payments and 1 more)"
    ) in text
    assert "Criticality: low\n" in crq_text._fmt_supporting_asset(_item("low", _derived(None), exposure="internal"))
    assert crq_text._fmt_criticality("unknown", "medium") == "medium (derived; declared: unknown)"


# What the merge shows ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("other", "shown", "source", "derived"),
    [
        (_other("manual", "low"), "low", "manual", False),
        (_other("manual", "very_high"), "very_high", "manual", False),
        (_other("manual", "unknown"), "medium", "opencrq", True),
        # Another source's higher level is never lowered; its lower one gives way.
        (_other("openaev", "very_high"), "very_high", "openaev", False),
        (_other("entra", "high"), "high", "entra", False),
        (_other("opencti", "medium"), "medium", "opencti", False),
        (_other("openaev", "low"), "medium", "opencrq", True),
    ],
)
def test_a_derived_level_against_another_record(other: dict[str, Any], shown: str, source: str, derived: bool) -> None:
    for rows in (
        (_crq("unknown", _derived("medium", "CRM")), other),
        (other, _crq("unknown", _derived("medium", "CRM"))),
    ):
        value = _merged(*rows)
        assert (value.value, value.source, value.derived is not None) == (shown, source, derived)
        assert ("derived" in value.as_dict()) is derived


def test_a_declared_level_keeps_its_rank_over_a_typed_one() -> None:
    assert _merged(_crq("medium"), _other("manual", "very_high")).value == "medium"
    # The declared level outranks the typed one, so the derived one still applies (#7355): typing never lowers the asset.
    for typed in ("low", "medium", "very_high"):
        value = _merged(_crq("low", _derived("high", "CRM")), _other("manual", typed))
        assert (value.value, value.source) == ("high", "opencrq") and value.derived


def test_an_administrators_own_order_is_followed() -> None:
    crq = _crq("unknown", _derived("medium", "CRM"))
    value = _merged(crq, _other("manual", "very_high"), precedence={"criticality": ["opencrq"]}, local_fields=())
    assert (value.value, value.source) == ("medium", "opencrq") and value.derived
    value = _merged(crq, _other("openaev", "low"), precedence={"criticality": ["openaev"]})
    assert (value.value, value.source) == ("low", "openaev")


# What the scope gate counts ----------------------------------------------------------------------


def _gate_profile(asset: dict[str, Any], group: str = "", **policy: Any) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "assets_exposure": [{**asset, "group": "Servers" if group else ""}],
            "asset_groups": [{"name": "Servers", "criticality": group}] if group else [],
            "primary_assets": [{"name": "Payments", "criticality": policy.pop("primary", "high")}],
            "prioritization_policy": policy,
        }
    )


@pytest.mark.parametrize(
    ("asset", "expected"),
    [
        (_crq("unknown", _derived("low", "CRM")), "high"),
        (_crq("unknown", _derived("medium", "CRM")), "high"),
        (_crq("unknown", _derived("very_high", "CRM")), "very_high"),
        (_crq("low", _derived("medium", "CRM")), "medium"),
        # A declared or typed level behaves as before: the group gives nothing.
        (_crq("low"), "low"),
        (_other("manual", "medium"), "medium"),
    ],
)
def test_a_derived_level_never_lowers_what_the_group_gives(asset: dict[str, Any], expected: str) -> None:
    profile = _gate_profile(asset, group="high")
    assert oc.effective_criticality(profile, profile.assets_exposure[0]) == expected


def _finding(**evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="vulnerability",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-7321",
        source_provider="defender",
        source_external_id="finding-1",
        evidence={"assets": ["srv-1"], "cvss": 8.8, "kev": True, "running_version": "1.0", **evidence},
    )


def test_the_gate_names_the_group_when_it_gives_the_higher_level() -> None:
    profile = _gate_profile(_crq("unknown", _derived("low", "CRM")), group="high")
    decision = gate.decide(profile, _finding(), primary_assets=pa.PrimaryAssetIndex(loaded=True), today=TODAY)
    assert decision.record["scope"]["sources"] == [{"from": "asset_group", "name": "srv-1", "criticality": "high"}]


@pytest.mark.parametrize("held_by", ["shared_name", "fixed_build"])
def test_a_derived_level_counts_as_a_primary_asset(held_by: str) -> None:
    """The one linked primary asset is a namesake's, or is reached by a device at the fix: held. #7389: a level derived
    from the asset's own primary assets is on the primary side, so it passes the primary minimum as they would."""
    link = pa.Link(pa.primary_asset_key("Payments"), "manual", ())
    if held_by == "fixed_build":
        reacher = pa.Reacher(name="srv-1", keys={"srv-1"}, os_family="Windows", os_builds={"10.0.17763.9500"})
        reacher.products = {"windows": "Windows"}
        reacher.links.append((link, "asset", "srv-1"))
        index = pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])
        facts = _finding(software=["Windows"], fixed_versions=["10.0.17763.9487"])
    else:
        reacher = pa.Reacher(name="srv-1", keys={"srv-1", "other-id"}, products={})
        reacher.links.append((link, "asset", "srv-1"))
        index = pa.PrimaryAssetIndex(
            loaded=True,
            reachers=[reacher],
            namesakes=[pa.Namesake("srv-1", frozenset({"srv-1"}), frozenset(), linked=False)],
        )
        facts = _finding()
    outcomes = []
    for derived in (_derived(None), _derived("very_high", "CRM")):
        profile = _gate_profile(
            _crq("unknown", derived),
            primary="medium",
            min_primary_asset_criticality="medium",
            scope_min_criticality="high",
        )
        decision = gate.decide(profile, facts, primary_assets=index, today=TODAY)
        outcomes.append((decision.outcome, decision.record["reason_code"]))
    held = "asset_name_shared" if held_by == "shared_name" else "version_not_verified"
    assert outcomes == [("to_validate", held), ("case", "in_scope")]


# What leaves XTM One -----------------------------------------------------------------------------


def _profile(*rows: dict[str, Any]) -> oc.OrganizationProfile:
    return oc.parse_profile({"name": "Acme", "assets_exposure": list(rows)})


def test_an_opencti_system_never_gets_a_derived_level() -> None:
    derived = _crq("unknown", _derived("high", "Payments"))
    plan = cti_out.plan_opencti_outbound(_profile(derived), {}, {}, {})
    assert "x_opencti_criticality" not in plan.bodies["srv-1"] and plan.create == [("srv-1", "unknown")]
    plan = cti_out.plan_opencti_outbound(_profile(_crq("low", _derived("high", "Payments"))), {}, {}, {})
    assert plan.bodies["srv-1"]["x_opencti_criticality"] == "low"


def test_a_system_that_carries_a_level_keeps_it() -> None:
    node = {"id": "s1", "name": "srv-1", "x_opencti_system_category": "host", "x_opencti_criticality": "medium"}
    profile = _profile(_crq("unknown", _derived("high", "Payments")))
    plan = cti_out.plan_opencti_outbound(profile, {}, {"s1": node}, {"system:srv-1": "s1"})
    assert not plan.update and not plan.patches and not plan.delete


def test_the_round_trip_through_opencti_sends_opencrq_nothing_as_declared() -> None:
    crq = _crq("unknown", _derived("high", "Payments"))
    body = cti_out.plan_opencti_outbound(_profile(crq), {}, {}, {}).bodies["srv-1"]
    imported = _other("opencti", str(body.get("x_opencti_criticality") or "unknown"), "s1")
    pushed = crq_out.push_body("a1", [imported, crq])
    assert pushed is not None and "criticality" not in pushed
    # The guard itself, whatever record holds the derived level.
    held = {**imported, "criticality": "high", "criticality_derived": crq["criticality_derived"]}
    assert "criticality" not in (crq_out.push_body("a1", [held]) or {"criticality": ""})


def test_an_ai_target_is_pushed_with_the_level_it_states() -> None:
    origin = _crq("low", _derived("high", "CRM"))["criticality_derived"]
    row = _profile({**_other("manual", "high"), "criticality_derived": origin}).assets_exposure[0]
    assert aev_out._ai_target_body(row, None)["asset_criticality"] == "LOW"


def test_a_derived_level_alone_starts_no_push() -> None:
    row = _profile(_crq("unknown", _derived("high", "Payments"))).assets_exposure[0]
    assert not outbound_row_matches(row, {"criticality": ["high"]})
    assert outbound_row_matches(row, {}) and outbound_row_matches(row, {"criticality": ["unknown"]})
    declared = _profile(_crq("high")).assets_exposure[0]
    assert outbound_row_matches(declared, {"criticality": ["high"]})


# What a person changes ---------------------------------------------------------------------------


def test_a_level_a_person_sets_is_no_derived_one() -> None:
    before = _crq("unknown", _derived("high", "Payments"))
    assert "criticality_derived" not in records._changed_row(before, {"criticality": "low"}, "api")
    assert records._changed_row(before, {"tags": ["x"]}, "api")["criticality_derived"]
    assert records._changed_row(before, {"criticality": "high"}, "api")["criticality_derived"]
