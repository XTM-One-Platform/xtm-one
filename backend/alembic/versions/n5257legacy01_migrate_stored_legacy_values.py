"""migrate the stored values still read under a former name, so their readers can go (#5257)

Sam, 13 Dec 2026: no alias, legacy or deprecated path in the release. Each value below was
read under its former name by a reader kept for the rows written before a rename; this
revision rewrites those rows to the current value, and the readers are removed with it:

* ``users.concierge_companion``: a ``pet`` still on the former built-in ``alfred`` becomes
  ``butler`` (``h121healthpet`` did it once; a row written since by an old build is caught).
* ``agent_skills.tags``: a company-managed built-in skill still tagged ``slug:<former>``
  (Platform Health S1 and #1943) is retagged ``slug:<current>``, when no other
  company-managed row holds the current slug (that one wins; the seed removes the former
  as stale). Same row, same id: every agent's ``skill_ids`` keeps pointing at it.
* ``agents.slug`` / ``agents.tags`` / ``agents.name``: a company-managed Platform Health
  member still on its former slug (``concierge*``, ``health-module-analyst``) takes its
  current slug when free, its ``concierge`` tag becomes ``health``, and the orchestrator
  still named by a former default (``Concierge``, ``Alfred``) is named ``Platform Health``.
* ``assignments.name``: a seeded Platform Health assignment still under its former name is
  renamed on the member that now carries the current slug, when the member has no row
  under the current name yet.
* ``audit_logs``: ``concierge.*`` actions become ``health.*`` and the entity types
  ``concierge_cycle``, ``concierge_pet``, ``concierge_settings`` and ``agent_group`` become
  ``health_cycle``, ``health_pet``, ``health_settings`` and ``flow``. Only those two columns.
* ``ctem_case_events``: a ``state`` event naming a status of the first case model
  (``needs_attention``, ``in_progress``) names its current one (``new``, ``remediating``).
  ``ctem_cases.state`` cannot hold them (``ck_ctem_cases_state_valid``).
* ``health_check_findings.doc_link``: a link stored before #1348 as a path of the platform
  host (``/docs/<page>#<anchor>``) becomes the absolute documentation URL.
* ``work_items.fleet_impact``: an item that declared its follow-through in a
  ``FOLLOW-THROUGH (EA)`` description section and has no impact gets the impact that
  section was read as: its creator, kind ``capability``.

Every map is frozen here: a migration never follows a later edit of the code.

Lock profile: data only, no DDL. The two tables that may be large (``audit_logs``,
``ctem_case_events``) are rewritten in an ``autocommit_block``, one ``UPDATE`` of at most
``BATCH`` rows committed at a time under the session ``lock_timeout`` (backend/AGENTS.md,
"Database migrations (safety)", rule 4); a rewritten row no longer matches, so an
interrupted run resumes where it stopped. The other tables hold a handful of rows.

Idempotent: a second run finds nothing to rewrite. Downgrade is a no-op on purpose: the
previous release reads every current value natively (its readers mapped the former names
onto the current ones), so nothing must be written back, and writing back would be wrong
for the rows written under the current name from the start.

Revision ID: n5257legacy01
Revises: u5257presv101
Create Date: 2026-12-13 09:50:00.000000
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT

revision: str = "n5257legacy01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5257presv101"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: Rows one batch of a large table rewrites, each batch committed on its own (rule 4).
BATCH = 5000

PETS: dict[str, str] = {"alfred": "butler"}
SKILL_SLUGS: dict[str, str] = {
    "concierge-quality-analyst": "health-quality-analyst",
    "concierge-experimenter": "health-experimenter",
    "concierge-flow-lab": "health-flow-lab",
    "health-opencti-checks": "health-module-checks",
}
AGENT_SLUGS: dict[str, str] = {
    "concierge": "platform-health",
    "concierge-memory-steward": "health-memory-steward",
    "concierge-quality-analyst": "health-quality-analyst",
    "concierge-flow-lab": "health-flow-lab",
    "concierge-experimenter": "health-experimenter",
    "health-module-analyst": "health-opencti-checker",
}
FORMER_AGENT_TAG = "concierge"
AGENT_TAG = "health"
ORCHESTRATOR_SLUG = "platform-health"
FORMER_DEFAULT_NAMES: tuple[str, ...] = ("Concierge", "Alfred")
DEFAULT_NAME = "Platform Health"
#: Former assignment name -> (the current slug of its agent, current name).
ASSIGNMENT_NAMES: dict[str, tuple[str, str]] = {
    "Concierge memory consolidation": ("health-memory-steward", "Platform Health memory consolidation"),
    "Concierge quality review": ("health-quality-analyst", "Platform Health quality review"),
    "Concierge flow review": ("health-flow-lab", "Platform Health flow review"),
    "Concierge investigation": ("platform-health", "Platform Health investigation"),
    "Concierge weekly digest": ("platform-health", "Platform Health weekly digest"),
    "Platform Health module investigation": ("health-opencti-checker", "Platform Health OpenCTI checks"),
}
AUDIT_ACTIONS: dict[str, str] = {
    "concierge.dataset_build": "health.dataset_build",
    "concierge.evaluation_launch": "health.evaluation_launch",
    "concierge.dry_run_write": "health.dry_run_write",
    "concierge.sandbox_run": "health.sandbox_run",
}
AUDIT_ENTITY_TYPES: dict[str, str] = {
    "concierge_cycle": "health_cycle",
    "concierge_pet": "health_pet",
    "concierge_settings": "health_settings",
    "agent_group": "flow",
}
CASE_STATES: dict[str, str] = {"needs_attention": "new", "in_progress": "remediating"}
DOCS_BASE_URL = "https://filigran.io/docs/"
DOCS_RELATIVE_PREFIX = "/docs/"
#: The page that replaced the pages a relative link named; the new page has no section per checker.
DOCS_REPLACED_PAGES: dict[str, str] = {
    "administration/health": "xtm-one/administer/platform-health",
    "administration/platform-health": "xtm-one/administer/platform-health",
}
FOLLOW_THROUGH_HEADING = "FOLLOW-THROUGH (EA)"


# -- Pure rewrites (tested in tests/test_stored_legacy_values_migration_5257.py) --------------


def load_json(value: Any) -> Any:
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def rewrite_pet(stored: Any) -> dict | None:
    """*stored* with its ``pet`` on the current built-in slug; ``None`` when nothing changes."""
    if not isinstance(stored, dict):
        return None
    pet = stored.get("pet")
    if not isinstance(pet, str) or pet not in PETS:
        return None
    return {**stored, "pet": PETS[pet]}


def skill_slug(tags: Any) -> str | None:
    """The seed slug a skill's *tags* carry (``slug:<slug>``), ``None`` when none."""
    if not isinstance(tags, list):
        return None
    for tag in tags:
        if isinstance(tag, str) and tag.startswith("slug:"):
            return tag.removeprefix("slug:")
    return None


def retag_skill(tags: Any) -> list | None:
    """*tags* with a former seed slug tag replaced by its current one; ``None`` when nothing changes."""
    former = skill_slug(tags)
    if former not in SKILL_SLUGS:
        return None
    return [f"slug:{SKILL_SLUGS[former]}" if tag == f"slug:{former}" else tag for tag in tags]


def retag_agent(tags: Any) -> list:
    """An agent's *tags* with the former fleet tag dropped and the fleet tag present once."""
    kept = [tag for tag in (tags if isinstance(tags, list) else []) if tag != FORMER_AGENT_TAG]
    return kept if AGENT_TAG in kept else [*kept, AGENT_TAG]


def absolute_docs_link(link: str) -> str | None:
    """*link* as an absolute documentation URL; ``None`` when it is not a relative one."""
    if not link.startswith(DOCS_RELATIVE_PREFIX):
        return None
    page, _, anchor = link.removeprefix(DOCS_RELATIVE_PREFIX).partition("#")
    page = page.strip("/").removesuffix(".md")
    if page in DOCS_REPLACED_PAGES:
        return f"{DOCS_BASE_URL}{DOCS_REPLACED_PAGES[page]}/"
    url = f"{DOCS_BASE_URL}{page}/" if page else DOCS_BASE_URL
    return f"{url}#{anchor}" if anchor else url


def follow_through_impact(description: Any, creator: Any) -> dict | None:
    """The impact a description's follow-through section was read as; ``None`` when it has none."""
    if creator is None or not isinstance(description, str) or FOLLOW_THROUGH_HEADING not in description:
        return None
    return {"targets": [str(creator)], "kind": "capability", "instructions": None}


# -- Database steps ----------------------------------------------------------------------------


def _table_columns(conn: sa.engine.Connection, table: str) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": table},
        )
    }


def _pets(conn: sa.engine.Connection) -> int:
    if "concierge_companion" not in _table_columns(conn, "users"):
        return 0
    done = 0
    for former in PETS:
        rows = conn.execute(
            sa.text("SELECT id, concierge_companion FROM users WHERE CAST(concierge_companion AS TEXT) LIKE :m"),
            {"m": f'%"{former}"%'},
        ).fetchall()
        for row in rows:
            new = rewrite_pet(load_json(row.concierge_companion))
            if new is not None:
                conn.execute(
                    sa.text("UPDATE users SET concierge_companion = CAST(:v AS JSON) WHERE id = :id"),
                    {"id": row.id, "v": json.dumps(new)},
                )
                done += 1
    return done


def _skills(conn: sa.engine.Connection) -> int:
    rows = conn.execute(
        sa.text("SELECT id, tags FROM agent_skills WHERE is_company_managed IS TRUE AND tags IS NOT NULL")
    ).fetchall()
    held = {skill_slug(load_json(row.tags)) for row in rows}
    done = 0
    for row in rows:
        tags = load_json(row.tags)
        new = retag_skill(tags)
        if new is None or SKILL_SLUGS[skill_slug(tags) or ""] in held:
            continue
        conn.execute(
            sa.text("UPDATE agent_skills SET tags = CAST(:v AS JSON) WHERE id = :id"),
            {"id": row.id, "v": json.dumps(new)},
        )
        held.add(skill_slug(new))
        done += 1
    return done


def _agents(conn: sa.engine.Connection) -> int:
    done = 0
    for former, current in AGENT_SLUGS.items():
        row = conn.execute(
            sa.text("SELECT id, tags FROM agents WHERE slug = :s AND is_company_managed IS TRUE"), {"s": former}
        ).first()
        if row is None:
            continue
        if conn.execute(sa.text("SELECT 1 FROM agents WHERE slug = :s"), {"s": current}).first() is not None:
            logger.warning("#5257: agent %s keeps its former slug %r: %r is already held", row.id, former, current)
            continue
        conn.execute(
            sa.text("UPDATE agents SET slug = :s, tags = CAST(:t AS JSON) WHERE id = :id"),
            {"id": row.id, "s": current, "t": json.dumps(retag_agent(load_json(row.tags)))},
        )
        done += 1
    rows = conn.execute(
        sa.text(
            "SELECT id, tags FROM agents WHERE is_company_managed IS TRUE AND slug IN :slugs "
            "AND CAST(tags AS TEXT) LIKE :m"
        ).bindparams(sa.bindparam("slugs", expanding=True)),
        {"slugs": sorted(set(AGENT_SLUGS.values())), "m": f'%"{FORMER_AGENT_TAG}"%'},
    ).fetchall()
    for row in rows:
        conn.execute(
            sa.text("UPDATE agents SET tags = CAST(:t AS JSON) WHERE id = :id"),
            {"id": row.id, "t": json.dumps(retag_agent(load_json(row.tags)))},
        )
    conn.execute(
        sa.text(
            "UPDATE agents SET name = :n WHERE slug = :s AND is_company_managed IS TRUE AND name IN :former"
        ).bindparams(sa.bindparam("former", expanding=True)),
        {"n": DEFAULT_NAME, "s": ORCHESTRATOR_SLUG, "former": list(FORMER_DEFAULT_NAMES)},
    )
    return done


def _assignments(conn: sa.engine.Connection) -> int:
    done = 0
    for former, (agent_slug, current) in ASSIGNMENT_NAMES.items():
        done += conn.execute(
            sa.text(
                """
                UPDATE assignments AS a SET name = CAST(:current AS VARCHAR)
                 WHERE a.name = :former
                   AND a.agent_id IN (SELECT id FROM agents WHERE slug = :slug AND is_company_managed IS TRUE)
                   AND NOT EXISTS (SELECT 1 FROM assignments AS o WHERE o.agent_id = a.agent_id AND o.name = CAST(:current AS VARCHAR))
                """
            ),
            {"former": former, "current": current, "slug": agent_slug},
        ).rowcount
    return done


def _docs_links(conn: sa.engine.Connection) -> int:
    rows = conn.execute(
        sa.text("SELECT id, doc_link FROM health_check_findings WHERE doc_link LIKE :p"),
        {"p": f"{DOCS_RELATIVE_PREFIX}%"},
    ).fetchall()
    for row in rows:
        conn.execute(
            sa.text("UPDATE health_check_findings SET doc_link = :v WHERE id = :id"),
            {"id": row.id, "v": absolute_docs_link(row.doc_link)},
        )
    return len(rows)


def _fleet_impacts(conn: sa.engine.Connection) -> int:
    rows = conn.execute(
        sa.text(
            "SELECT id, description, created_by_agent_id FROM work_items "
            "WHERE fleet_impact IS NULL AND created_by_agent_id IS NOT NULL AND description LIKE :m"
        ),
        {"m": f"%{FOLLOW_THROUGH_HEADING}%"},
    ).fetchall()
    for row in rows:
        conn.execute(
            sa.text("UPDATE work_items SET fleet_impact = CAST(:v AS JSON) WHERE id = :id"),
            {"id": row.id, "v": json.dumps(follow_through_impact(row.description, row.created_by_agent_id))},
        )
    return len(rows)


#: One batch of each column rewrite: a rewritten row no longer matches, so the loop ends.
_AUDIT_ACTION_BATCH = sa.text(
    "UPDATE audit_logs SET action = :new WHERE id IN (SELECT id FROM audit_logs WHERE action = :old LIMIT :batch)"
)
_AUDIT_ENTITY_TYPE_BATCH = sa.text(
    "UPDATE audit_logs SET entity_type = :new WHERE id IN "
    "(SELECT id FROM audit_logs WHERE entity_type = :old LIMIT :batch)"
)
_CASE_EVENT_FROM_BATCH = sa.text(
    "UPDATE ctem_case_events SET from_value = :new WHERE id IN "
    "(SELECT id FROM ctem_case_events WHERE kind = 'state' AND from_value = :old LIMIT :batch)"
)
_CASE_EVENT_TO_BATCH = sa.text(
    "UPDATE ctem_case_events SET to_value = :new WHERE id IN "
    "(SELECT id FROM ctem_case_events WHERE kind = 'state' AND to_value = :old LIMIT :batch)"
)


def _run_in_batches(conn: sa.engine.Connection, statement: sa.TextClause, params: dict[str, object]) -> int:
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    total = 0
    try:
        while True:
            updated = conn.execute(statement, {**params, "batch": BATCH}).rowcount
            if not updated:
                return total
            total += updated
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})


def upgrade() -> None:
    conn = op.get_bind()
    logger.info("#5257: %s companion preference(s) moved to the current pet", _pets(conn))
    logger.info("#5257: %s built-in skill(s) retagged on their current slug", _skills(conn))
    logger.info("#5257: %s Platform Health member(s) moved to their current slug", _agents(conn))
    logger.info("#5257: %s Platform Health assignment(s) renamed", _assignments(conn))
    logger.info("#5257: %s health finding documentation link(s) made absolute", _docs_links(conn))
    logger.info("#5257: %s work item follow-through section(s) stored as fleet impact", _fleet_impacts(conn))
    with op.get_context().autocommit_block():
        batch_conn = op.get_bind()
        for old, new in AUDIT_ACTIONS.items():
            n = _run_in_batches(batch_conn, _AUDIT_ACTION_BATCH, {"old": old, "new": new})
            logger.info("#5257: %s audit entr(y/ies) %s -> %s", n, old, new)
        for old, new in AUDIT_ENTITY_TYPES.items():
            n = _run_in_batches(batch_conn, _AUDIT_ENTITY_TYPE_BATCH, {"old": old, "new": new})
            logger.info("#5257: %s audit entr(y/ies) of type %s -> %s", n, old, new)
        for column, statement in (("from_value", _CASE_EVENT_FROM_BATCH), ("to_value", _CASE_EVENT_TO_BATCH)):
            for old, new in CASE_STATES.items():
                n = _run_in_batches(batch_conn, statement, {"old": old, "new": new})
                logger.info("#5257: %s case state event(s) %s %s -> %s", n, column, old, new)


def downgrade() -> None:
    """Nothing to write back: the previous release reads every current value natively."""
