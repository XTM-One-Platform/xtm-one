"""A partial asset or group upsert by ``source`` + ``external_id`` keeps the stored name (#5085).

Pure: :func:`plan_record_upsert` is planned against stored records in memory
with the record service's own validators, so no database is needed.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services import organization_asset_records as records
from app.services import organization_context_rows as rows

_VALIDATE = {"assets": records.validate_asset, "asset_groups": records.validate_group}


def _stored(section: str, name: str) -> dict[tuple[str, str], dict[str, Any]]:
    row = _VALIDATE[section]({"name": name, "source": "openaev", "external_id": "x-1"})
    return {("openaev", "x-1"): row}


@pytest.mark.parametrize("section", ["assets", "asset_groups"])
def test_an_owner_only_row_updates_the_stored_record_and_keeps_its_name(section: str) -> None:
    stored = _stored(section, "Paris office")
    plan = rows.plan_record_upsert(
        section,
        "openaev",
        [{"external_id": "x-1", "owner": "Blue team"}],
        validate=_VALIDATE[section],
        stored=stored,
        names={},
    )
    assert plan.refused == []
    assert plan.updated == ["Paris office"]
    assert [(w["name"], w["owner"]) for w in plan.writes] == [("Paris office", "Blue team")]


@pytest.mark.parametrize("section", ["assets", "asset_groups"])
def test_an_owner_only_row_with_no_stored_record_still_needs_a_name(section: str) -> None:
    plan = rows.plan_record_upsert(
        section,
        "openaev",
        [{"external_id": "x-1", "owner": "Blue team"}],
        validate=_VALIDATE[section],
        stored={},
        names={},
    )
    assert plan.writes == []
    assert len(plan.refused) == 1 and plan.refused[0][1] == "name: Field required"


@pytest.mark.parametrize("section", ["assets", "asset_groups"])
def test_a_row_sending_another_name_still_renames_the_record(section: str) -> None:
    stored = _stored(section, "Paris office")
    plan = rows.plan_record_upsert(
        section,
        "openaev",
        [{"external_id": "x-1", "name": "Lyon office"}],
        validate=_VALIDATE[section],
        stored=stored,
        names={},
    )
    assert plan.updated == ["Lyon office"]
    assert [w["name"] for w in plan.writes] == ["Lyon office"]


@pytest.mark.parametrize("section", ["assets", "asset_groups"])
def test_an_external_id_only_row_on_a_stored_record_is_unchanged(section: str) -> None:
    stored = _stored(section, "Paris office")
    plan = rows.plan_record_upsert(
        section, "openaev", [{"external_id": "x-1"}], validate=_VALIDATE[section], stored=stored, names={}
    )
    assert (plan.unchanged, plan.writes, plan.refused) == (["Paris office"], [], [])
