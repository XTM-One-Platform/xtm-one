"""A production-shaped database for the migration replay (``test_migration_replay_seeded.py``).

An empty database passes a data migration that fails on real rows: ``s5251domset01``
bound a parameter as two types and stopped production at startup, while CI, whose
tables were empty, passed it. The replay therefore seeds the database of the
previous release before it upgrades it:

- ``full_profile()``: an organization profile with every field filled (one entry
  per list, every nested field set), built from ``OrganizationProfile``'s own
  schema, so a field added later is filled with no change here;
- ``seed_every_table()``: one row in every table of the schema as it stands at the
  starting revision (reflected, not the current models), the profiles filled with
  ``full_profile()``, the other columns with plain values of their type, the
  foreign keys pointing at the rows already written. A row a check constraint
  refuses is retried with the required columns only; a table no row fits is named
  in the result, never hidden.

Every value is fixed (no randomness): two runs seed the same rows.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

#: The first revision of the replay when no release is named: this many steps under head.
DEFAULT_REPLAY_DEPTH = 40

_NAMESPACE = uuid.UUID("6f0d2c8e-5d0b-4c39-9d43-6d1f6b0b5e11")
_WHEN = dt.datetime(2026, 1, 15, 9, 30, tzinfo=dt.UTC)

#: Values a plain string of the schema cannot guess (a validator reads them), by field name.
_STRING_HINTS: dict[str, Any] = {
    "regions": "FR",
    "owned_domains": "example.com",
    "address_ranges": "192.0.2.0/24",
    "currency": "EUR",
    "case_default_owner": "owner@example.com",
    "case_decision_fallback": "group:00000000-0000-4000-8000-000000000001",
    "email": "owner@example.com",
    "url": "https://example.com/replay",
    "cidr": "192.0.2.0/24",
    "domain": "example.com",
    "ip": "192.0.2.10",
    "cve": "CVE-2026-0001",
    "repository": "https://github.com/example/replay",
    "repositories": "example/replay",
    "from_currency": "USD",
    "to_currency": "EUR",
    "ai_target_provider": "openai_compatible",
    # Must belong to the entry's category: empty is always valid.
    "subcategory": "",
}


def _resolve(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        node = schema["$defs"][node["$ref"].rsplit("/", 1)[-1]]
    return node


def _string(node: dict[str, Any], name: str) -> str:
    if node.get("enum"):
        return next((v for v in node["enum"] if v), node["enum"][0])
    if "const" in node:
        return node["const"]
    if name in _STRING_HINTS:
        return _STRING_HINTS[name]
    fmt = node.get("format")
    if fmt == "date-time":
        return _WHEN.isoformat()
    if fmt == "date":
        return _WHEN.date().isoformat()
    if fmt in ("uuid", "uuid4"):
        return str(uuid.uuid5(_NAMESPACE, name))
    if fmt == "email":
        return "owner@example.com"
    if fmt in ("uri", "url"):
        return "https://example.com/replay"
    value = f"replay {name}".strip()
    limit = node.get("maxLength")
    return value[:limit] if limit else value


def example(schema: dict[str, Any], node: dict[str, Any], name: str = "") -> Any:
    """One value of *node* with every field filled and every list holding one entry."""
    node = _resolve(schema, node)
    if "anyOf" in node or "oneOf" in node:
        options = [o for o in node.get("anyOf", node.get("oneOf", [])) if _resolve(schema, o).get("type") != "null"]
        return example(schema, options[0], name) if options else None
    if "allOf" in node:
        return example(schema, node["allOf"][0], name)
    kind = node.get("type")
    if kind == "object" or "properties" in node:
        props = node.get("properties") or {}
        if props:
            return {key: example(schema, sub, key) for key, sub in props.items()}
        extra = node.get("additionalProperties")
        if isinstance(extra, dict):
            return {"replay-key": example(schema, extra, name)}
        return {}
    if kind == "array":
        items = node.get("items") or {}
        count = max(1, int(node.get("minItems") or 0))
        return [example(schema, items, name) for _ in range(count)]
    if kind == "string":
        return _string(node, name)
    if kind == "integer":
        low = node.get("minimum", node.get("exclusiveMinimum", 0) + (1 if "exclusiveMinimum" in node else 0))
        high = node.get("maximum")
        value = max(int(low), 1)
        return min(value, int(high)) if high is not None else value
    if kind == "number":
        low = float(node.get("minimum", 0))
        high = node.get("maximum")
        value = max(low, 1.0)
        return min(value, float(high)) if high is not None else value
    if kind == "boolean":
        return True
    return node.get("default")


def full_profile() -> dict[str, Any]:
    """An organization profile with every field filled, valid for ``OrganizationProfile``."""
    from app.services.organization.profile import OrganizationProfile

    schema = OrganizationProfile.model_json_schema()
    profile = example(schema, schema)
    # A value a validator refuses (a key that must name a known source, a pair of fields that
    # must differ) leaves the profile; everything else stays filled.
    for _ in range(20):
        try:
            OrganizationProfile.model_validate(profile)
        except ValidationError as exc:
            for error in exc.errors():
                _drop(profile, error["loc"])
            continue
        return profile
    OrganizationProfile.model_validate(profile)
    return profile


def _drop(document: Any, loc: tuple[Any, ...]) -> None:
    """Remove the value at *loc* (its innermost dict key or list entry that exists)."""
    path: list[tuple[Any, Any]] = []
    node = document
    for part in loc:
        in_dict = isinstance(node, dict) and part in node
        in_list = isinstance(node, list) and isinstance(part, int) and part < len(node)
        if not (in_dict or in_list):
            break
        path.append((node, part))
        node = node[part]
    if path:
        container, key = path[-1]
        del container[key]


@dataclass
class SeedReport:
    """What ``seed_every_table`` wrote: rows per table, and the tables no row fits with the reason."""

    rows: dict[str, int] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)


def _plain_value(table: sa.Table, column: sa.Column) -> Any:
    name = f"{table.name}.{column.name}"
    kind = column.type
    if isinstance(kind, postgresql.UUID | sa.Uuid):
        value = uuid.uuid5(_NAMESPACE, name)
        return value if getattr(kind, "as_uuid", True) else str(value)
    if isinstance(kind, sa.Enum):
        return kind.enums[0]
    if isinstance(kind, sa.Boolean):
        return True
    if isinstance(kind, sa.DateTime):
        return _WHEN
    if isinstance(kind, sa.Date):
        return _WHEN.date()
    if isinstance(kind, sa.Interval):
        return dt.timedelta(hours=1)
    if isinstance(kind, sa.Integer | sa.Numeric | sa.Float):
        return 1
    if isinstance(kind, postgresql.ARRAY):
        return []
    if isinstance(kind, postgresql.JSONB | sa.JSON):
        return {}
    if isinstance(kind, sa.LargeBinary):
        return b"replay"
    if isinstance(kind, sa.String):
        value = "replay"
        return value[: kind.length] if kind.length else value
    return None


def check_hints(constraints: Iterable[str], columns: Iterable[str]) -> dict[str, Any]:
    """A value each column's check constraints accept, read off their text as PostgreSQL stores it.

    ``(kind)::text = ANY (ARRAY['a'::character varying, ...])`` and ``kind = 'a'`` give ``'a'``;
    ``n >= 5`` gives 5 and ``n > 5`` gives 6. A column no constraint names has no hint.
    """
    hints: dict[str, Any] = {}
    texts = list(constraints)
    for column in columns:
        name = re.escape(column)
        literal = re.compile(rf"\(?\b{name}\b\)?(?:::[a-z ]+)?\s*=\s*(?:ANY\s*\(\(?ARRAY\[)?'([^']*)'")
        bound = re.compile(rf"\(?\b{name}\b\)?\s*(>=|>)\s*\(?(-?\d+)")
        for text in texts:
            found = literal.search(text)
            if found:
                hints[column] = found.group(1)
                break
            found = bound.search(text)
            if found:
                hints[column] = int(found.group(2)) + (1 if found.group(1) == ">" else 0)
                break
    return hints


def _row(
    conn: sa.Connection,
    table: sa.Table,
    profile: dict[str, Any],
    *,
    required_only: bool,
    hints: dict[str, Any],
) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for column in table.columns:
        required = not column.nullable and column.server_default is None
        if required_only and not required and not column.primary_key:
            continue
        refs = list(column.foreign_keys)
        if refs:
            target = refs[0].column
            found = conn.execute(sa.select(target).limit(1)).scalar()
            if found is None and required:
                raise LookupError(f"no row in {target.table.name} for {column.name}")
            if found is not None:
                row[column.name] = found
            continue
        if table.name == "organization_profiles" and column.name == "profile":
            row[column.name] = profile
            continue
        value = _plain_value(table, column)
        hint = hints.get(column.name)
        if hint is not None and isinstance(hint, type(value)) and not isinstance(value, bool):
            value = hint
        if value is None:
            if required:
                raise LookupError(f"no plain value for {column.name} ({column.type})")
            continue
        row[column.name] = value
    return row


def _insert(conn: sa.Connection, table: sa.Table, profile: dict[str, Any]) -> str | None:
    """One row in *table*; ``None`` once written, else why no row fits."""
    # A row the migrations already wrote (the primary organization) is the row of the table.
    if conn.execute(sa.select(sa.func.count()).select_from(table)).scalar():
        return None
    checks = [c.get("sqltext") or "" for c in sa.inspect(conn).get_check_constraints(table.name)]
    hints = check_hints(checks, [c.name for c in table.columns])
    reason = ""
    for required_only in (False, True):
        try:
            row = _row(conn, table, profile, required_only=required_only, hints=hints)
        except LookupError as exc:
            reason = str(exc)
            continue
        savepoint = conn.begin_nested()
        try:
            conn.execute(table.insert().values(**row))
        except sa.exc.DBAPIError as exc:
            savepoint.rollback()
            reason = str(exc.orig).splitlines()[0][:300]
            continue
        savepoint.commit()
        return None
    return reason or "no row fits"


def release_heads(revisions: dict[str, tuple[str, ...]], files: dict[str, str], released: Iterable[str]) -> list[str]:
    """The head(s) of a release, from the migration files it shipped.

    *revisions* maps each revision id to its down revisions, *files* each revision id
    to its file name, *released* the file names of ``alembic/versions`` at the release's
    tag (``git ls-tree``): its heads are its revisions no other of them revises.
    """
    shipped = {rev for rev, name in files.items() if name in set(released)}
    parents = {parent for rev in shipped for parent in revisions[rev]}
    return sorted(shipped - parents)


def seed_every_table(conn: sa.Connection, *, skip: Iterable[str] = ("alembic_version",)) -> SeedReport:
    """One row in every table of the schema *conn* sees, profiles filled (see the module docstring)."""
    metadata = sa.MetaData()
    metadata.reflect(conn)
    profile = full_profile()
    report = SeedReport()
    pending = [t for t in metadata.sorted_tables if t.name not in set(skip)]
    # A cycle of foreign keys leaves a table before the one it needs: a second pass writes it.
    for _ in range(2):
        refused: list[sa.Table] = []
        for table in pending:
            reason = _insert(conn, table, profile)
            if reason is None:
                report.rows[table.name] = 1
                report.refused.pop(table.name, None)
            else:
                report.refused[table.name] = reason
                refused.append(table)
        pending = refused
        if not pending:
            break
    # A profile row the migrations wrote holds what they wrote: every profile gets the full one.
    if "organization_profiles" in metadata.tables:
        profiles = metadata.tables["organization_profiles"]
        conn.execute(profiles.update().values(profile=profile))
    return report
