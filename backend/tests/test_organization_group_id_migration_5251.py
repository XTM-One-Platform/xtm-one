"""Migration u5251orggrp01 (#5251 S7d): the retired organization_context group id leaves stored selections."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "u5251orggrp01_drop_organization_context_group_id.py"
)


def _migration():
    spec = importlib.util.spec_from_file_location("u5251orggrp01", _PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("ids", "allowed", "expected"),
    [
        (["web", "organization_context"], None, (["web", "inventory"], None)),
        (["organization_context", "inventory"], None, (["inventory"], None)),
        (
            ["organization_context", "inventory"],
            {"organization_context": ["upsert_inventory_rows", "update_organization"], "inventory": ["search_assets"]},
            (["inventory"], {"inventory": ["search_assets", "upsert_inventory_rows"]}),
        ),
        (
            ["inventory"],
            {"organization_context": ["upsert_inventory_rows"]},
            (["inventory"], None),
        ),
        (["web"], {"web": ["web_fetch"]}, (["web"], {"web": ["web_fetch"]})),
        (None, None, (None, None)),
    ],
)
def test_the_retired_id_is_rewritten_without_gaining_or_losing(ids, allowed, expected) -> None:
    module = _migration()
    assert module.migrate_selection(ids, allowed) == expected
    # Idempotent.
    assert module.migrate_selection(*expected) == expected


def test_the_alias_is_gone() -> None:
    import importlib.util

    # #5257: the runtime alias module is gone with every former id.
    assert importlib.util.find_spec("app.services.builtin_tool_aliases") is None
