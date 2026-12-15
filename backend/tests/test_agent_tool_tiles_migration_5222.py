"""#5222 slice 2: the tile migration keeps every reachable function, gains none, and is idempotent."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_MIGRATION = Path(__file__).resolve().parents[1] / "alembic/versions/t5222tiles01_agent_tool_tiles_by_domain.py"


def _migration():
    spec = importlib.util.spec_from_file_location("t5222tiles01", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M = _migration()

#: The functions each former source offered (main before #5222), written out.
_FORMER_CTEM = (
    M.SIGNAL_FUNCTIONS
    | M.CTEM_TO_INVENTORY
    | {
        "list_ctem_cases",
        "get_ctem_case",
        "create_ctem_case",
        "update_ctem_case",
        "get_ctem_stage_assessment",
        "ctem_ticket_priorities",
        "get_ctem_cases_settings",
    }
)


def _before(ids, allowed, *, context: bool) -> set[str]:
    """What a stored selection reached before the tiles (the former four sources)."""
    reach: set[str] = set()
    allowed = allowed or {}
    for group in ids:
        scope = allowed.get(group)
        if group == "ctem":
            reach |= _FORMER_CTEM if scope is None else set(scope) & _FORMER_CTEM
        elif group in ("organization_context", "inventory"):
            writes = M.PROFILE_TO_INVENTORY if scope is None else set(scope) & M.PROFILE_TO_INVENTORY
            reach |= {M.FORMER_WRITE_NAMES.get(fn, fn) for fn in writes}
    if context:
        reach |= set(M.INVENTORY_READS)
    return reach


def _after(ids, allowed) -> set[str]:
    """What it reaches after: each tile's functions, narrowed by its list."""
    tiles = {
        "signals": M.SIGNAL_FUNCTIONS,
        "inventory": set(M.INVENTORY_TILE),
        "ctem": _FORMER_CTEM - M.SIGNAL_FUNCTIONS - M.CTEM_TO_INVENTORY,
    }
    reach: set[str] = set()
    allowed = allowed or {}
    assert "organization_context" not in ids
    for group in ids:
        if group in tiles:
            scope = allowed.get(group)
            reach |= tiles[group] if scope is None else set(scope) & tiles[group]
    return reach


_FIXTURES = [
    # context on only
    (["web"], None, True),
    # ctem only, context off
    (["ctem"], None, False),
    # ctem and context on
    (["files", "ctem"], None, True),
    # scoped ctem list: a few signal, case and findings functions
    (["ctem"], {"ctem": ["list_ctem_signals", "list_ctem_cases", "list_exposure_findings"]}, False),
    # the profile group unscoped, context on
    (["organization_context"], None, True),
    # the profile group scoped to one write and the profile update, context off
    (["organization_context"], {"organization_context": ["update_organization", "run_organization_import"]}, False),
    # #5192: profile + inventory groups, scoped inventory list
    (["organization_context", "inventory"], {"inventory": ["list_inventory_syncs"]}, False),
    # everything at once
    (["ctem", "organization_context", "inventory", "web"], {"ctem": ["get_ctem_case"]}, True),
]


@pytest.mark.parametrize(("ids", "allowed", "context"), _FIXTURES)
def test_union_before_equals_union_after(ids, allowed, context) -> None:
    new_ids, new_allowed = M.migrate_selection(ids, allowed, context=context)
    assert _after(new_ids, new_allowed) == _before(ids, allowed, context=context)
    assert len(new_ids) == len(set(new_ids))


@pytest.mark.parametrize(("ids", "allowed", "context"), _FIXTURES)
def test_the_migration_is_idempotent(ids, allowed, context) -> None:
    once = M.migrate_selection(ids, allowed, context=context)
    assert M.migrate_selection(*once, context=context) == once


def test_context_only_gets_the_inventory_reads_and_nothing_else() -> None:
    ids, allowed = M.migrate_selection(["web"], None, context=True)
    assert ids == ["web", "inventory"]
    assert allowed == {"inventory": list(M.INVENTORY_READS)}


def test_ctem_gains_signals_and_inventory_right_after_it() -> None:
    ids, allowed = M.migrate_selection(["files", "ctem", "web"], None, context=False)
    assert ids == ["files", "ctem", "signals", "inventory", "web"]
    # Unscoped ctem held the findings and the summary, not the reads or the writes.
    assert allowed == {"inventory": ["get_inventory_summary", "list_exposure_findings", "get_exposure_finding"]}


def test_ctem_with_context_and_profile_holds_the_whole_inventory_tile_unscoped() -> None:
    ids, allowed = M.migrate_selection(["ctem", "organization_context"], None, context=True)
    assert ids == ["ctem", "signals", "inventory"]
    assert allowed is None


def test_a_null_selection_and_an_off_context_without_groups_are_left_as_is() -> None:
    assert M.migrate_selection(None, None, context=True) == (None, None)
    assert M.migrate_selection(["web"], {"web": ["fetch"]}, context=False) == (["web"], {"web": ["fetch"]})


@pytest.mark.parametrize(
    ("assignment", "agent", "expected"),
    [
        (None, None, True),
        ("inherit", "off", False),
        ("always", "off", True),
        ("off", "always", False),
        (None, "always", True),
    ],
)
def test_context_resolves_like_the_runtime(assignment, agent, expected) -> None:
    assert M.context_on(assignment, agent) is expected


def test_the_migration_lists_match_the_runtime_tiles() -> None:
    from app.services.builtin_tools.ctem import (cases_tool_names,
                                                 signals_tool_names)
    from app.services.builtin_tools.inventory_query import \
        INVENTORY_QUERY_TOOLS
    from app.services.builtin_tools.inventory_tile import inventory_tool_names

    # The settings writes are new in S3, the findings reader run is new in #5342: no stored selection
    # held them, so the migration never grants them.
    new_writes = {"update_ctem_signals_settings", "update_ctem_cases_settings", "run_ctem_findings_reader"}
    assert set(signals_tool_names()) - new_writes == M.SIGNAL_FUNCTIONS
    assert set(inventory_tool_names()) == set(M.INVENTORY_TILE)
    assert tuple(INVENTORY_QUERY_TOOLS) == M.INVENTORY_READS
    assert not set(cases_tool_names()) & (M.SIGNAL_FUNCTIONS | set(M.INVENTORY_TILE))


def test_one_alembic_head() -> None:
    assert M.down_revision == "a5194artshare1"
