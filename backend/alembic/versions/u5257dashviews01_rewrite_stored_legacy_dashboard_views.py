"""rewrite the stored legacy validation views of dashboards

#5257 S3-rest (no legacy, Sam 13 Dec 2026): ``dashboard_definition`` read five
validation views XTM One drew before it reproduced its modules' own
(``LEGACY_TYPES``, and ``LEGACY_VIEWS`` for a version 1 widget) as their
replacement on every read. Those readers are gone, so every stored spec of
``custom_dashboards`` and ``custom_dashboard_versions`` is rewritten here, in
its own form:

- version 2 definition: ``visualizations.*.type`` and the keys of
  ``defaults.visualizations``;
- manifest (``x_xtm_one``): ``x_xtm_one.widgets.*.visualization.type`` and
  ``x_xtm_one.defaults.visualizations``;
- version 1: ``widgets[].view``.

An OpenAEV platform widget takes the view its module draws it with when that
is a validation view (the frozen ``check_native`` rule below), else the legacy
view's replacement. Idempotent: a second pass finds nothing. Downgrade is a
no-op: the replacement is the only view every release since #5257 draws.

Revision ID: u5257dashviews01
Revises: u5251orggrp01
Create Date: 2026-12-13 15:30:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "u5257dashviews01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5251orggrp01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Written out: a migration never imports a map that later releases may change.
LEGACY_TYPES: dict[str, str] = {
    "xtm.validationgates": "xtm.exposureconsole",
    "xtm.exposuregauge": "xtm.scoregauge",
    "xtm.resiliencerings": "xtm.ringgauge",
    "xtm.outcomecards": "xtm.domaincards",
    "xtm.outcomegrid": "xtm.outcomematrix",
}
LEGACY_VIEWS: dict[str, str] = {
    "gates": "xtm.validationgates",
    "exposure": "xtm.exposuregauge",
    "resilience": "xtm.resiliencerings",
    "outcomecards": "xtm.outcomecards",
    "outcomegrid": "xtm.outcomegrid",
}
#: The frozen ``check_native(...).preferred_view`` rule, outcome views only: OpenAEV is the one
#: module that draws a widget type with a validation view (OpenCTI and OpenCRQ never do).
OPENAEV_OUTCOME_VIEWS: dict[str, str] = {
    "command-center": "xtm.exposureconsole",
    "exposure-score": "xtm.scoregauge",
    "resilience-gauge": "xtm.ringgauge",
    "average": "xtm.domaincards",
    "security-coverage": "xtm.outcomematrix",
    "attack-path": "xtm.pathgraph",
}
_EXTENSION = "x_xtm_one"


def replacement(viz_type: str, source: object, native: object = None) -> str:
    """The view a legacy validation view becomes (pure): its OpenAEV module's own, else the map's."""
    if isinstance(source, dict) and source.get("type") == "platform":
        options = source.get("options") if isinstance(source.get("options"), dict) else {}
        if options.get("source") == "openaev":
            body = native if isinstance(native, dict) else options.get("native")
            preferred = OPENAEV_OUTCOME_VIEWS.get((body or {}).get("widget_type")) if isinstance(body, dict) else None
            if preferred:
                return preferred
    return LEGACY_TYPES[viz_type]


def _defaults(holder: dict) -> bool:
    defaults = (
        (holder.get("defaults") or {}).get("visualizations") if isinstance(holder.get("defaults"), dict) else None
    )
    changed = False
    if isinstance(defaults, dict):
        for legacy, new in LEGACY_TYPES.items():
            if legacy in defaults:
                moved = defaults.pop(legacy)
                defaults.setdefault(new, moved)
                changed = True
    return changed


def _primary(viz: dict) -> str | None:
    sources = viz.get("dataSources")
    primary = sources.get("primary") if isinstance(sources, dict) else None
    return primary if isinstance(primary, str) else None


def migrate_spec(spec: object) -> object:
    """*spec* with no legacy validation view (pure; a new object only when something changed)."""
    if not isinstance(spec, dict):
        return spec
    spec = json.loads(json.dumps(spec))
    changed = False
    extension = spec.get(_EXTENSION)
    if isinstance(spec.get("widgets"), dict) and isinstance(extension, dict):
        widgets = spec["widgets"]
        sources = extension.get("sources") if isinstance(extension.get("sources"), dict) else {}
        for vid, entry in (
            (extension.get("widgets") or {}).items() if isinstance(extension.get("widgets"), dict) else []
        ):
            viz = entry.get("visualization") if isinstance(entry, dict) else None
            if isinstance(viz, dict) and viz.get("type") in LEGACY_TYPES:
                sid = _primary(viz)
                source = sources.get(sid) if sid else None
                host = (source or {}).get("hostedBy") if isinstance(source, dict) else None
                native = widgets.get(host or vid)
                viz["type"] = replacement(viz["type"], source, native)
                changed = True
        changed = _defaults(extension) or changed
    elif spec.get("version") == 2:
        sources = spec.get("dataSources") if isinstance(spec.get("dataSources"), dict) else {}
        visualizations = spec.get("visualizations")
        for viz in visualizations.values() if isinstance(visualizations, dict) else []:
            if isinstance(viz, dict) and viz.get("type") in LEGACY_TYPES:
                sid = _primary(viz)
                viz["type"] = replacement(viz["type"], sources.get(sid) if sid else None)
                changed = True
        changed = _defaults(spec) or changed
    elif isinstance(spec.get("widgets"), list):
        for widget in spec["widgets"]:
            if isinstance(widget, dict) and widget.get("view") in LEGACY_VIEWS:
                source = {"type": "platform", "options": widget}
                widget["view"] = replacement(LEGACY_VIEWS[widget["view"]], source).removeprefix("xtm.")
                changed = True
    return spec if changed else None


def upgrade() -> None:
    conn = op.get_bind()
    #: A row worth reading names a legacy type, or a version 1 view among the legacy ones.
    pattern = "|".join(t.removeprefix("xtm.") for t in LEGACY_TYPES) + '|"view": ?"(' + "|".join(LEGACY_VIEWS) + ')"'
    for table in ("custom_dashboards", "custom_dashboard_versions"):
        rows = conn.execute(
            sa.text(
                f"SELECT id, spec FROM {table} "  # noqa: S608 - fixed names
                "WHERE CAST(spec AS TEXT) ~ :pattern"
            ),
            {"pattern": pattern},
        ).fetchall()
        for row in rows:
            spec = row.spec
            if isinstance(spec, str):
                try:
                    spec = json.loads(spec)
                except ValueError:
                    continue
            new = migrate_spec(spec)
            if new is None:
                continue
            conn.execute(
                sa.text(f"UPDATE {table} SET spec = CAST(:spec AS JSON) WHERE id = :id"),  # noqa: S608 - fixed names
                {"id": row.id, "spec": json.dumps(new)},
            )


def downgrade() -> None:
    """No-op: the replacement is the only view every release since #5257 draws."""
