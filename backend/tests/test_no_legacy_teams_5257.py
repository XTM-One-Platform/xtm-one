"""Release 1212, no legacy (#5257): the former Teams forms are refused.

- the two-part ``client_id||client_secret`` bot credential builds no tool;
- migration ``u5257teamscred01`` moves a stored two-part credential to the
  current ``||client_id||client_secret`` form, idempotently, and back on downgrade;
"""

import importlib.util
from pathlib import Path

from app.integrations.providers import teams_bot

_MIGRATION = next(
    (Path(__file__).resolve().parents[1] / "alembic" / "versions").glob("u5257teamscred01_*.py")
)


def _migration():
    spec = importlib.util.spec_from_file_location("u5257teamscred01", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_former_two_part_bot_credential_builds_no_tool():
    assert teams_bot.build_tools("client-id||client-secret", executor=None) == []


def test_the_migration_moves_a_two_part_credential_to_the_current_form():
    m = _migration()
    assert m.to_current_form("cid||secret") == "||cid||secret"
    # Idempotent: the current form, an empty or a malformed value is left alone.
    for value in ("||cid||secret", "tenant||cid||secret", "", "cid", "||secret"):
        assert m.to_current_form(value) is None
    assert m.to_current_form(m.to_current_form("cid||secret")) is None


def test_the_downgrade_puts_an_empty_tenant_credential_back_in_two_parts():
    m = _migration()
    assert m.to_former_form("||cid||secret") == "cid||secret"
    assert m.to_former_form("tenant||cid||secret") is None
    assert m.to_former_form("cid||secret") is None


def test_the_migration_revises_one_parent():
    # The parent is not pinned: the chain re-points it; test_single_head covers the order.
    m = _migration()
    assert m.revision == "u5257teamscred01"
    assert isinstance(m.down_revision, str) and m.down_revision
