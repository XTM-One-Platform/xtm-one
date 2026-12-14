"""stamp every stored user, group and platform quota config with the current rules

#5257, slice S8a-1: the legacy quota reading goes.

A quota type config saved before the quota rules update carried no
``rules_version`` and was read with the old rules at every request (a user or
group value with no limit was Unlimited, a group without a limit yielded to a
sibling group with a number, an agentic ``0`` under the license pool was
replaced by the pool). This migration rewrites each such value once, as a save
from the admin screens would write it today:

* user and group: a type config with no limit at all becomes the explicit
  Unlimited (``{"unlimited": true, "default": null}``), which is what it meant
  at its tier; one with a limit keeps it; both are stamped ``rules_version: 2``;
* platform: every type config is stamped ``rules_version: 2``.

From then on the current rules apply to every stored value (Sam, 13 Dec 2026:
no legacy reading kept): a group without a limit now ranks as Unlimited and an
agentic ``0`` is a hard stop under the license pool.

Idempotent: a value already stamped is left as it is. The three tables hold one
row per user, group or platform, read once and rewritten row by row.

Downgrade: nothing to restore. The previous release reads a stamped value with
the current rules natively, so a stamped config stays as it is.

Revision ID: s5257quota1
Revises: u5257ctemtimers01
"""

import json
import logging
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "s5257quota1"
down_revision: str | None = "u5257ctemtimers01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

RULES_VERSION_KEY = "rules_version"
RULES_VERSION = 2
UNLIMITED_KEY = "unlimited"

#: Table -> True when its rows are user / group overrides (no limit = Unlimited).
_TABLES = {"users": True, "groups": True, "platform_settings": False}


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _has_limit(cfg: dict) -> bool:
    per_model = cfg.get("per_model")
    return (
        _is_number(cfg.get("default"))
        or _is_number(cfg.get("platform_limit"))
        or (isinstance(per_model, dict) and bool(per_model))
    )


def stamp_type_config(cfg: dict, *, override: bool) -> dict:
    """One unstamped type config as a save writes it under the current rules."""
    if cfg.get(RULES_VERSION_KEY) == RULES_VERSION:
        return cfg
    stamped = dict(cfg)
    if override and not _has_limit(stamped) and stamped.get(UNLIMITED_KEY) is not True:
        stamped = {k: v for k, v in stamped.items() if k != "per_model"}
        stamped[UNLIMITED_KEY] = True
        stamped["default"] = None
    stamped[RULES_VERSION_KEY] = RULES_VERSION
    return stamped


def stamp_quota_config(cfg: object, *, override: bool) -> object:
    """A stored ``quota_config`` with every non-empty type config stamped."""
    if not isinstance(cfg, dict):
        return cfg
    return {
        quota_type: (
            stamp_type_config(type_cfg, override=override)
            if isinstance(type_cfg, dict) and type_cfg
            else type_cfg
        )
        for quota_type, type_cfg in cfg.items()
    }


def upgrade() -> None:
    conn = op.get_bind()
    for table, override in _TABLES.items():
        rows = conn.execute(
            sa.text(f"SELECT id, quota_config FROM {table} WHERE quota_config IS NOT NULL")  # noqa: S608 - module constant
        ).all()
        changed = 0
        for row_id, raw in rows:
            stored = json.loads(raw) if isinstance(raw, str) else raw
            stamped = stamp_quota_config(stored, override=override)
            if stamped == stored:
                continue
            conn.execute(
                sa.text(f"UPDATE {table} SET quota_config = CAST(:cfg AS json) WHERE id = :id"),  # noqa: S608 - module constant
                {"cfg": json.dumps(stamped), "id": row_id},
            )
            changed += 1
        logger.info("#5257: %s %s quota config(s) stamped with the current rules", changed, table)


def downgrade() -> None:
    # The previous release reads a stamped value natively: nothing to restore.
    logger.info("#5257: stamped quota configs are kept on downgrade")
