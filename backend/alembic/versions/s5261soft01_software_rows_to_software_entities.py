"""move the typed software rows into the Software entities (one software store)

#5261: the organization's software lived in two stores. The Software entities
(``organization_software``, #1495) are what the Software tab, its Origin filter
and the asset pages read; the typed rows of the former profile ``software``
list (``inventory_entries`` kind ``software`` since #5251 S4b) were still read
by the CVE matcher as "rows typed before the move" and counted by the Sources
table as "Entered by hand", while the Software tab showed none of them.

Upgrade, per organization, each typed row in its list order:

- no Software of its vendor and product (any ecosystem; a row with no vendor
  matches the one Software of that product when there is exactly one): a
  Software is created, ``origin`` ``manual``, its sources the row's source
  (``manual`` when empty), its name ``vendor product``, its CPE kept as
  ``cpe_override`` (a CPE 2.3 string; anything else is left out and counted),
  its version stored as a version of the software;
- a Software of its vendor and product exists: the row's CPE becomes that
  Software's ``cpe_override`` when it has neither an override nor a CPE;
  nothing else of it changes.

Then the rows are deleted. What each row did is kept in
``inventory_software_moves`` so the downgrade puts the rows back, deletes the
Software it created and clears the overrides it gave. Idempotent: a second
pass finds no typed row and changes nothing. No lock-taking DDL on a live
table: the one table created is new, with no foreign key.

Revision ID: s5261soft01
Revises: u5257teamscred01
Create Date: 2026-12-13 09:40:00.000000
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "s5261soft01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5257teamscred01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_MOVES = "inventory_software_moves"
#: Written out: a migration never imports a rule that later releases may change.
_COMPANY_FORMS = re.compile(r"[,.]?\s+(inc|llc|ltd|gmbh|corp|corporation|sa|sas|ag|bv|plc|co)\.?$", re.IGNORECASE)


def key(value) -> str:
    """A vendor or product as ``organization_software`` indexes it (``software_store._key``)."""
    return " ".join(str(value or "").split()).casefold()


def display(vendor: str, product: str) -> str:
    """``vendor product`` unless the product already starts with the vendor (``Microsoft Teams``)."""
    vendor, product = vendor.strip(), product.strip()
    if not vendor:
        return product
    short = _COMPANY_FORMS.sub("", vendor).strip() or vendor
    if key(product).startswith(key(short)):
        return product
    return f"{short} {product}"


def valid_cpe(cpe: str) -> str:
    """*cpe* when it is a CPE 2.3 string (``software_store._check_cpe``), else empty."""
    cpe = (cpe or "").strip()
    return cpe if cpe.startswith("cpe:2.3:") and len(cpe.split(":")) >= 13 else ""


def plan_rows(rows: list[dict], software: list[dict]) -> list[dict]:
    """What each typed row does (pure, testable): ``create`` a Software, give a ``cpe`` or ``held``.

    *rows* are the entries' ``data`` in list order; *software* the stored Software
    ``{id, vendor_key, product_key, cpe, cpe_override}``. A created Software is held
    by the next row of the same vendor and product.
    """
    by_key: dict[tuple[str, str], dict] = {}
    by_product: dict[str, list[dict]] = {}
    for soft in software:
        k = (soft["vendor_key"], soft["product_key"])
        if k not in by_key:
            by_key[k] = soft
            by_product.setdefault(k[1], []).append(soft)
    out: list[dict] = []
    for row in rows:
        vendor = str(row.get("vendor") or "").strip()[:200]
        product = str(row.get("product") or "").strip()[:200]
        if not product:
            out.append({"action": "skipped", "row": row, "reason": "no product"})
            continue
        k = (key(vendor)[:200], key(product)[:200])
        held = by_key.get(k)
        if held is None and not vendor:
            same = by_product.get(k[1]) or []
            held = same[0] if len(same) == 1 else None
        cpe = valid_cpe(str(row.get("cpe") or ""))
        if held is not None:
            if cpe and not held.get("cpe_override") and not held.get("cpe"):
                held["cpe_override"] = cpe
                out.append({"action": "cpe", "row": row, "software_id": held["id"], "cpe": cpe})
            else:
                out.append({"action": "held", "row": row, "software_id": held["id"]})
            continue
        soft = {
            "id": str(uuid.uuid4()),
            "vendor": vendor,
            "product": product,
            "vendor_key": k[0],
            "product_key": k[1],
            "name": display(vendor, product)[:300],
            "cpe_override": cpe,
            "cpe": cpe,
            "version": str(row.get("version") or "").strip()[:100],
            "source": str(row.get("source") or "").strip().lower()[:80] or "manual",
            "bad_cpe": bool(str(row.get("cpe") or "").strip()) and not cpe,
        }
        by_key[k] = soft
        by_product.setdefault(k[1], []).append(soft)
        out.append({"action": "create", "row": row, "software_id": soft["id"], "software": soft})
    return out


def _table_exists(conn, table: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": table},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not _table_exists(conn, "inventory_entries") or not _table_exists(conn, "organization_software"):
        return
    orgs = [
        row[0]
        for row in conn.execute(
            sa.text("SELECT DISTINCT organization_id FROM inventory_entries WHERE kind = 'software'")
        ).all()
    ]
    # 1. Idempotency probe: no typed row left, nothing to do and no lock taken.
    if not orgs:
        return
    # 2. Pre-flight on the tables the moves write, 3. the lock_timeout safety belt.
    for table in ("inventory_entries", "organization_software", "organization_software_versions"):
        terminate_lock_holders(conn, table)
    set_lock_timeout(conn)
    # 4. Guarded DDL: a new table, no foreign key.
    op.execute(
        f"CREATE TABLE IF NOT EXISTS {_MOVES} ("
        "id UUID PRIMARY KEY, organization_id UUID NOT NULL, position INTEGER NOT NULL, "
        "data JSONB NOT NULL, action VARCHAR(10) NOT NULL, software_id UUID, cpe VARCHAR(300) NOT NULL DEFAULT '')"
    )
    for org in orgs:
        entries = conn.execute(
            sa.text(
                "SELECT id, position, data FROM inventory_entries "
                "WHERE organization_id = :org AND kind = 'software' ORDER BY position"
            ),
            {"org": org},
        ).all()
        software = [
            dict(row._mapping)
            for row in conn.execute(
                sa.text(
                    "SELECT CAST(id AS TEXT) AS id, vendor_key, product_key, cpe, cpe_override "
                    "FROM organization_software WHERE organization_id = :org ORDER BY name_key, id"
                ),
                {"org": org},
            ).all()
        ]
        plans = plan_rows([dict(e.data or {}) for e in entries], software)
        counts = {"create": 0, "cpe": 0, "held": 0, "skipped": 0, "bad_cpe": 0}
        for entry, plan in zip(entries, plans, strict=True):
            counts[plan["action"]] += 1
            if plan["action"] == "create":
                soft = plan["software"]
                counts["bad_cpe"] += int(soft["bad_cpe"])
                conn.execute(
                    sa.text(
                        "INSERT INTO organization_software (id, organization_id, vendor, product, vendor_key, "
                        "product_key, ecosystem, name, name_key, software_type, description, cpe, cpe_state, "
                        "cpe_override, purl, origin, sources, created_at, updated_at) VALUES (:id, :org, :vendor, "
                        ":product, :vendor_key, :product_key, '', :name, :name_key, 'application', '', :cpe, "
                        ":cpe_state, :cpe_override, '', 'manual', CAST(:sources AS JSONB), now(), now()) "
                        "ON CONFLICT ON CONSTRAINT uq_organization_software_key DO NOTHING"
                    ),
                    {
                        "id": soft["id"],
                        "org": org,
                        "vendor": soft["vendor"],
                        "product": soft["product"],
                        "vendor_key": soft["vendor_key"],
                        "product_key": soft["product_key"],
                        "name": soft["name"],
                        "name_key": key(soft["name"])[:300],
                        "cpe": soft["cpe"],
                        "cpe_state": "override" if soft["cpe_override"] else "unresolved",
                        "cpe_override": soft["cpe_override"],
                        "sources": json.dumps([soft["source"]]),
                    },
                )
                if soft["version"] and soft["version"] != "unknown":
                    conn.execute(
                        sa.text(
                            "INSERT INTO organization_software_versions (id, organization_id, software_id, version, "
                            "cpe, purl, eol) VALUES (:id, :org, :software_id, :version, '', '', '')"
                        ),
                        {"id": str(uuid.uuid4()), "org": org, "software_id": soft["id"], "version": soft["version"]},
                    )
            elif plan["action"] == "cpe":
                conn.execute(
                    sa.text(
                        "UPDATE organization_software SET cpe_override = CAST(:cpe AS VARCHAR), "
                        "cpe = CAST(:cpe AS VARCHAR), cpe_state = 'override', "
                        "updated_at = now() WHERE id = :id AND cpe_override = '' AND cpe = ''"
                    ),
                    {"id": plan["software_id"], "cpe": plan["cpe"]},
                )
            conn.execute(
                sa.text(
                    f"INSERT INTO {_MOVES} (id, organization_id, position, data, action, software_id, cpe) "  # noqa: S608 - fixed name
                    "VALUES (:id, :org, :position, CAST(:data AS JSONB), :action, :software_id, :cpe)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "org": org,
                    "position": entry.position,
                    "data": json.dumps(dict(entry.data or {})),
                    "action": plan["action"],
                    "software_id": plan.get("software_id"),
                    "cpe": plan.get("cpe", ""),
                },
            )
        conn.execute(
            sa.text("DELETE FROM inventory_entries WHERE organization_id = :org AND kind = 'software'"), {"org": org}
        )
        logger.info("#5261 organization %s software rows: %s", org, counts)


def downgrade() -> None:
    conn = op.get_bind()
    if not _table_exists(conn, _MOVES):
        return
    for table in ("inventory_entries", "organization_software", _MOVES):
        terminate_lock_holders(conn, table)
    set_lock_timeout(conn)
    moves = conn.execute(
        sa.text(f"SELECT organization_id, position, data, action, software_id, cpe FROM {_MOVES}")  # noqa: S608 - fixed name
    ).all()
    for move in moves:
        data = dict(move.data or {})
        conn.execute(
            sa.text(
                "INSERT INTO inventory_entries (id, organization_id, kind, position, name, data, created_at, "
                "updated_at) SELECT CAST(:id AS UUID), CAST(:org AS UUID), 'software', CAST(:position AS INTEGER), "
                "CAST(:name AS VARCHAR), CAST(:data AS JSONB), now(), now() "
                "WHERE NOT EXISTS (SELECT 1 FROM inventory_entries WHERE organization_id = CAST(:org AS UUID) "
                "AND kind = 'software' AND position = CAST(:position AS INTEGER))"
            ),
            {
                "id": str(uuid.uuid4()),
                "org": move.organization_id,
                "position": move.position,
                "name": str(data.get("product") or "")[:200],
                "data": json.dumps(data),
            },
        )
        if move.action == "create" and move.software_id is not None:
            conn.execute(sa.text("DELETE FROM organization_software WHERE id = :id"), {"id": move.software_id})
        elif move.action == "cpe" and move.software_id is not None:
            conn.execute(
                sa.text(
                    "UPDATE organization_software SET cpe_override = '', cpe = '', cpe_state = 'unresolved' "
                    "WHERE id = :id AND cpe_override = :cpe"
                ),
                {"id": move.software_id, "cpe": move.cpe},
            )
    op.execute(f"DROP TABLE IF EXISTS {_MOVES}")
