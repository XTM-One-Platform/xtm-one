"""Slice 2 of #1752: the agent tools carry profile fields, never the asset rows.

The asset records own the asset and group rows (#1543), each with its own lock
and history; ``update_organization_context`` refuses a row field and names the
row tool. The proposals and the AI draft this file also covered were removed
with #5187. No database: the pure functions.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import organization_profile_changes as proposals

PRIMARY = SimpleNamespace(role="primary")


@pytest.mark.parametrize("field", ["assets_exposure", "asset_groups"])
def test_a_row_field_change_is_refused_with_the_row_tool_named(field: str) -> None:
    with pytest.raises(proposals.ProfileChangeError, match="upsert_organization_rows") as caught:
        proposals.validate_field_changes(PRIMARY, {}, [{"field": field, "value": [{"name": "host-1"}]}])
    assert f"'{field}' holds rows" in str(caught.value)


def test_the_refusal_names_the_section_that_writes_the_rows() -> None:
    assert "(section assets)" in proposals.row_field_refusal("assets_exposure")
    assert "(section asset_groups)" in proposals.row_field_refusal("asset_groups")


def test_a_profile_field_beside_the_rows_is_still_accepted() -> None:
    kept = proposals.validate_field_changes(PRIMARY, {}, [{"field": "sector", "value": "Retail"}])
    assert kept[0]["field"] == "sector"
