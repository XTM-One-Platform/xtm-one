# SPDX-License-Identifier: Apache-2.0

"""The primary assets an agent reads carry their live links (#3880).

``get_organization_context(category="primary_assets")`` served only the names a
person typed (``asset_names``); the links rules and OpenCRQ wrote in
``organization_primary_asset_links`` were invisible, so the CTEM Scoping stage
reported "0 of N primary assets linked". Each row now carries its link counts,
an unlinked row says 0, and the inventory line names both counts.
"""

import uuid
from typing import Any

import pytest

from app.agents.builtin_agents import _STAGE_DEFS, _stage_prompt
from app.services import organization_asset_records as records
from app.services import organization_context_categories as cats
from app.services import organization_context_injection as inj


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows


class _Db:
    """Answers the grouped link query with fixed rows and keeps the statement it ran."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result(self.rows)


# A: linked by a rule to 2 records; B: linked by hand (its asset_names); C: no link.
_LINK_ROWS = [("a", "rule", 2, 0), ("b", "manual", 1, 0)]
_PROFILE_ROWS = [
    {"name": "A", "criticality": "critical"},
    {"name": "B", "criticality": "high", "asset_names": ["srv-b"]},
    {"name": "C", "criticality": "medium"},
]


@pytest.mark.asyncio
async def test_coverage_counts_records_groups_and_sources_in_one_statement() -> None:
    db = _Db([*_LINK_ROWS, ("a", "opencrq", 3, 1)])
    coverage = await records.primary_asset_link_coverage(db, uuid.uuid4())  # type: ignore[arg-type]
    assert coverage == {
        "a": {"records": 5, "groups": 1, "by_source": {"rule": 2, "opencrq": 4}},
        "b": {"records": 1, "groups": 0, "by_source": {"manual": 1}},
    }
    assert len(db.statements) == 1
    sql = str(db.statements[0])
    assert "organization_primary_asset_links.removed IS false" in sql
    assert "GROUP BY organization_primary_asset_links.primary_asset_key, organization_primary_asset_links.source" in sql


@pytest.mark.asyncio
async def test_each_primary_asset_row_says_how_it_is_linked_and_an_unlinked_one_says_zero() -> None:
    coverage = await records.primary_asset_link_coverage(_Db(_LINK_ROWS), uuid.uuid4())  # type: ignore[arg-type]
    rows = {row["name"]: row for row in cats.with_link_counts(_PROFILE_ROWS, coverage)}
    assert rows["A"]["linked_records"] == 2 and rows["A"]["links_by_source"] == {"rule": 2}
    assert rows["B"]["linked_records"] == 1 and rows["B"]["links_by_source"] == {"manual": 1}
    assert rows["B"]["asset_names"] == ["srv-b"], "asset_names stays the list a person typed"
    assert rows["C"]["linked_records"] == 0 and rows["C"]["linked_groups"] == 0
    assert rows["C"]["links_by_source"] == {}
    linked = [name for name, row in rows.items() if row["linked_records"] or row["linked_groups"]]
    assert linked == ["A", "B"], "2 of 3 primary assets linked; only C needs a link"


def test_the_row_is_matched_on_the_link_key_whitespace_and_case_folded() -> None:
    coverage = {"employee workstations": {"records": 263, "groups": 0, "by_source": {"opencrq": 263}}}
    (row,) = cats.with_link_counts([{"name": "  Employee   Workstations "}], coverage)
    assert row["linked_records"] == 263


def test_the_inventory_line_names_both_primary_asset_counts() -> None:
    line = inj.render_inventory_line(
        {"assets": 10, "software": 4, "asset_groups": 1, "primary_assets": 2, "profile_primary_assets": 3}
    )
    assert "2 primary assets with linked assets (of 3 in the profile)" in line
    assert len(line) <= inj.INVENTORY_LINE_MAX_CHARS
    # Without the profile count the line reads as before.
    assert "1 asset groups, 2 primary assets." in inj.render_inventory_line(
        {"assets": 10, "software": 4, "asset_groups": 1, "primary_assets": 2}
    )


def test_every_stage_prompt_reads_primary_asset_coverage_from_the_links() -> None:
    for d in _STAGE_DEFS:
        prompt = _stage_prompt(d)
        assert "list_primary_assets" in prompt, d["key"]
        assert "never from asset_names alone" in prompt, d["key"]
