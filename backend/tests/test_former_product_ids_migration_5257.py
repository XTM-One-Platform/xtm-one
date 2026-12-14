"""Revision ``f5257prodids01`` moves the former product ids of the CTEM and inventory stores (#5257 S6).

The readers that accepted ``openbas`` (OpenAEV) and ``opengrc`` (OpenCRQ) are gone; these tests pin
that every store they read is covered by the move and that no reader is left.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
_MIGRATION = BACKEND / "alembic/versions/f5257prodids01_move_former_product_ids_in_ctem_and_inventory.py"


def _migration():
    spec = importlib.util.spec_from_file_location("f5257prodids01", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_moves_both_former_ids():
    module = _migration()
    assert module.revision == "f5257prodids01"
    assert module.FORMER_IDS == {"openbas": "openaev", "opengrc": "opencrq"}


def test_every_store_the_removed_readers_read_is_moved():
    tables = {(table, column) for table, column, _unique in _migration().SOURCE_COLUMNS}
    assert {
        ("ctem_signals", "source_provider"),
        ("ctem_surface_observations", "source_provider"),
        ("exposure_findings", "source_provider"),
        ("organization_context_syncs", "source"),
        ("organization_asset_records", "source"),
        ("organization_asset_groups", "source"),
        ("organization_asset_sources", "source"),
        ("ctem_case_issues", "source"),
        ("ctem_crypto_inventories", "source"),
    } <= tables


def test_validation_entries_move_and_are_idempotent():
    moved = _migration().moved_validations
    entries = [
        {"provider": "openbas", "simulation": "s1"},
        {"provider": "OpenGRC", "kind": "risk"},
        {"provider": "opencti"},
        "not a dict",
    ]
    out = moved(entries)
    assert out == [
        {"provider": "openaev", "simulation": "s1"},
        {"provider": "opencrq", "kind": "risk"},
        {"provider": "opencti"},
        "not a dict",
    ]
    assert moved(out) is None
    assert moved(None) is None


def test_no_reader_accepts_a_former_product_id():
    import re

    pattern = re.compile(r"[\"'](openbas|opengrc|obas)[\"']")
    allowed = {
        # The refusal of a registration under a former id (#5257 S2).
        "app/api/v1/platform.py",
    }
    offenders = []
    for path in (BACKEND / "app").rglob("*.py"):
        relative = path.relative_to(BACKEND).as_posix()
        if relative in allowed or "/migration_" in relative:
            continue
        if pattern.search(path.read_text(encoding="utf-8")):
            offenders.append(relative)
    assert offenders == []
