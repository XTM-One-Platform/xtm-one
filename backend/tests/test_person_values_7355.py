# SPDX-License-Identifier: Apache-2.0

"""#7355: what a person types on a synced asset is kept beside what its source sends, and the precedence decides."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.routing import APIRoute

from app.api.deps import require_admin
from app.api.v1.organization_profile import router
from app.services.inventory import asset_identity as identity
from app.services.inventory import person_values
from app.services.inventory.asset_records import validate_asset
from app.services.inventory.platform_import import SOURCED_FIELDS, person_fields

HAND_FIRST = {"criticality": ("hand", "*")}


def _row(source: str = "defender", **over: Any) -> dict[str, Any]:
    return validate_asset({"name": "srv-1", "category": "host", "source": source, "external_id": "d-1", **over})


def _typed(before: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return validate_asset(person_values.typed(before, {**before, **changes}))


def _synced(before: dict[str, Any], precedence: Any = None, **sent: Any) -> dict[str, Any]:
    """The row the next sync leaves when its source sends *sent*."""
    return validate_asset(person_values.keep(before, _row(before["source"], **sent), precedence))


def test_a_level_typed_where_the_source_sent_none_survives_the_next_syncs() -> None:
    row = _typed(_row(), criticality="high")
    assert row["criticality"] == "high"
    once = _synced(row)
    assert once["criticality"] == "high"
    assert _synced(once) == once == row


def test_a_person_wins_over_a_source_the_order_does_not_name_and_the_source_level_is_kept() -> None:
    row = _synced(_typed(_row(criticality="low"), criticality="very_high"), criticality="medium")
    assert (row["criticality"], row["set_by_person"]["source_criticality"]) == ("very_high", "medium")


def test_opencrq_wins_over_a_person_by_default_and_the_person_wins_when_the_order_says_so() -> None:
    """The order of #7321 decides; the value it leaves aside is kept, never lost."""
    row = _typed(_row("opencrq", criticality="low"), criticality="high")
    assert (row["criticality"], row["set_by_person"]["criticality"]) == ("low", "high")
    assert _synced(row, HAND_FIRST, criticality="low")["criticality"] == "high"


DERIVED = {"declared": "low", "criterion": "availability", "primary_assets": ["Payments"], "primary_assets_total": 1}


def test_a_level_opencrq_derives_still_applies_over_the_one_a_person_types() -> None:
    """OpenCRQ declares low and derives high: typing very high never turns the asset to low."""
    sent = {"criticality": "high", "criticality_derived": DERIVED}
    row = _typed(_row("opencrq", **sent), criticality="very_high")
    assert (row["criticality"], row["set_by_person"]["criticality"]) == ("high", "very_high")
    assert row["criticality_derived"]["primary_assets"] == ["Payments"]
    assert _synced(row, **sent) == row
    # The declared level alone, once nothing is derived any more; then the source's own back.
    assert _synced(row, criticality="low")["criticality"] == "low"
    back = _typed(row, criticality="unknown")
    assert back["criticality"] == "high" and back["criticality_derived"] and "set_by_person" not in back


def test_a_level_a_person_types_stands_over_a_derived_one_when_opencrq_declares_none() -> None:
    sent = {"criticality": "high", "criticality_derived": {**DERIVED, "declared": "unknown"}}
    row = _typed(_row("opencrq", **sent), criticality="very_high")
    assert row["criticality"] == "very_high" and "criticality_derived" not in row


def test_the_level_a_person_names_replaces_the_one_they_held_even_when_it_already_applied() -> None:
    row = _typed(_row("opencrq", criticality="low"), criticality="very_high")
    named = person_values.typed(row, {**row, "criticality": "low"}, level_named=True)
    assert (named["criticality"], named["set_by_person"]["criticality"]) == ("low", "low")
    # Another field saved leaves the person's level as it was.
    assert _typed(row, environment="production")["set_by_person"]["criticality"] == "very_high"


def test_unknown_gives_the_level_of_the_source_back() -> None:
    row = _typed(_typed(_row(criticality="low"), criticality="high"), criticality="unknown")
    assert row["criticality"] == "low"
    assert "set_by_person" not in row


def test_the_tags_added_are_kept_and_a_tag_of_the_source_stays() -> None:
    row = _typed(_row(tags=["edr"]), tags=["pci"])
    assert row["tags"] == ["edr", "pci"]
    assert _synced(row, tags=["edr", "windows"])["tags"] == ["edr", "windows", "pci"]
    assert _typed(row, tags=["edr"])["tags"] == ["edr"]


def test_a_change_of_another_field_types_no_level() -> None:
    assert "set_by_person" not in _typed(_row(criticality="low"), environment="production")


def test_a_row_entered_by_hand_holds_its_values_itself() -> None:
    row = _typed(_row("manual"), criticality="high", tags=["pci"])
    assert (row["criticality"], row["tags"]) == ("high", ["pci"])
    assert "set_by_person" not in row


def test_the_asset_names_the_person_as_the_origin_and_both_values() -> None:
    row = _typed(_row(criticality="low", tags=["edr"]), criticality="high", description="Runs payments", tags=["pci"])
    fields = {k: v for k, v in row.items() if k not in ("source", "external_id", "sync_id")}
    picked = identity.resolve_fields([identity.SourceRecord(source="defender", external_id="d-1", fields=fields)])
    assert (picked["criticality"].value, picked["criticality"].source) == ("high", "manual")
    # What the asset page reads: each record's own value, the person's apart.
    given = {name: {c["source"]: c["value"] for c in picked[name].candidates} for name in ("criticality", "tags")}
    assert given["criticality"] == {"defender": "low", "manual": "high"}
    assert given["tags"] == {"defender": ["edr"], "manual": ["edr", "pci"]}
    assert picked["description"].value == "Runs payments"
    assert "set_by_person" not in picked


@pytest.mark.parametrize("path", ["/assets/records/{record_id}", "/assets/bulk-update"])
def test_only_an_administrator_changes_an_asset(path: str) -> None:
    writes = [r for r in router.routes if isinstance(r, APIRoute) and r.path == path and r.methods & {"PATCH", "POST"}]
    assert writes
    assert all(require_admin in [d.call for d in route.dependant.dependencies] for route in writes)


@pytest.mark.parametrize("section", ["assets", "asset_groups", "primary_assets"])
def test_the_fields_a_person_sets_are_the_ones_the_sync_keeps(section: str) -> None:
    fields = person_fields(section)
    assert "sensor_active_at" not in fields
    assert set(SOURCED_FIELDS[section][3]) - {"sensor_active_at"} <= set(fields)
    assert ({"criticality", "tags", "description"} <= set(fields)) is (section == "assets")
