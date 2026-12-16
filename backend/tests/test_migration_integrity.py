"""Validate Alembic migration history integrity (no database required).

Checks performed:
1. No duplicate revision IDs
2. No orphaned migrations (down_revision references a non-existent revision)
3. Exactly one head (single linear tip after merges)
4. Connected DAG from base(s) to head
5. At least one base migration
6. Lock safety: every NEW migration that emits lock-taking DDL must set a
   ``lock_timeout`` safety belt (see ``test_lock_taking_ddl_sets_lock_timeout``)
7. Typed binds: a raw SQL parameter PostgreSQL cannot type from one column is
   written ``CAST(:p AS <type>)`` (see ``test_raw_sql_binds_are_typed``)
8. Data migrations tested on rows (rule 9 of migrations-safety.md): a migration whose
   raw SQL copies or rewrites rows is named by a PostgreSQL test (see ``test_data_migrations_are_tested_on_rows``)
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

import pytest

VERSIONS_DIR = Path(__file__).resolve().parent.parent / "alembic" / "versions"

# Squash baseline: the entire migration history was collapsed
# into a single baseline that recreates the full schema from
# ``Base.metadata``.  A baseline only ever executes against an EMPTY database
# (fresh installs ``create_all`` + ``stamp head`` — the body never runs;
# existing installs are re-stamped onto the baseline per the release notes),
# so its ``op.create_table`` / ``op.create_index`` / ``op.drop_*`` statements
# can never contend for locks with live traffic.  It is therefore exempt from
# the lock-timeout belt requirement below.
_BASELINE_REVISIONS: frozenset[str] = frozenset({
    "d046bcdf345f_baseline_schema.py",
})


def _extract_assignments(filepath: Path) -> dict[str, ast.expr]:
    """Return top-level assignment targets from a migration file."""
    source = filepath.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(filepath))
    assignments: dict[str, ast.expr] = {}
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id] = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            assignments[node.target.id] = node.value
    return assignments


def _eval_literal(node: ast.expr) -> str | tuple | None:
    """Safely evaluate an AST node to a string literal, tuple of strings, or None.

    Raises ValueError for unsupported expression shapes.
    """
    if isinstance(node, ast.Constant):
        if node.value is None or isinstance(node.value, str):
            return node.value
        raise ValueError(
            f"unsupported constant type {type(node.value).__name__} (expected str or None)"
        )
    if isinstance(node, ast.Tuple):
        return tuple(_eval_literal(elt) for elt in node.elts)
    raise ValueError(f"unsupported AST node type {type(node).__name__}")


def parse_migration(filepath: Path) -> dict:
    """Extract revision metadata from a single migration file."""
    assigns = _extract_assignments(filepath)

    revision = _eval_literal(assigns["revision"]) if "revision" in assigns else None
    down_raw = _eval_literal(assigns["down_revision"]) if "down_revision" in assigns else None

    if revision is not None and not isinstance(revision, str):
        raise ValueError(f"revision is not a string: {revision!r}")

    if down_raw is None:
        down_revisions: tuple[str, ...] = ()
    elif isinstance(down_raw, str):
        down_revisions = (down_raw,)
    elif isinstance(down_raw, tuple):
        for entry in down_raw:
            if not isinstance(entry, str):
                raise ValueError(
                    f"down_revision tuple contains non-string entry: {entry!r}"
                )
        down_revisions = down_raw  # type: ignore[assignment]
    else:
        raise ValueError(f"down_revision is not str/tuple/None: {down_raw!r}")

    return {
        "revision": revision,
        "down_revisions": down_revisions,
        "file": filepath.name,
    }


@pytest.fixture(scope="module")
def migrations():
    """Parse all migration files and return the list + any parse errors."""
    migration_files = sorted(VERSIONS_DIR.glob("*.py"))
    assert migration_files, f"No migration files found in {VERSIONS_DIR}"

    errors: list[str] = []
    parsed: list[dict] = []
    for f in migration_files:
        if f.name.startswith("__"):
            continue
        try:
            m = parse_migration(f)
        except Exception as exc:
            errors.append(f"Failed to parse {f.name}: {exc}")
            continue
        # A non-dunder ``*.py`` file in ``alembic/versions/`` with no
        # ``revision`` assignment (or a non-string one) is a malformed
        # migration script.  Fail loudly so a half-written file can't
        # silently slip past the DAG checks below — historically a
        # `continue` here hid that exact bug.
        if not isinstance(m["revision"], str) or not m["revision"]:
            errors.append(
                f"{f.name}: missing or non-string `revision = …` assignment"
            )
            continue
        parsed.append(m)

    assert not errors, (
        f"{len(errors)} migration file(s) failed to parse:\n"
        + "\n".join(f"  - {e}" for e in errors)
    )
    return parsed


def test_no_duplicate_revisions(migrations):
    """No two migration files should share the same revision ID."""
    seen: dict[str, str] = {}
    duplicates: list[str] = []
    for m in migrations:
        rev = m["revision"]
        if rev in seen:
            duplicates.append(
                f"Duplicate '{rev}' in {m['file']} (already in {seen[rev]})"
            )
        else:
            seen[rev] = m["file"]
    assert not duplicates, "\n".join(duplicates)


def test_no_orphaned_down_revisions(migrations):
    """Every down_revision must reference an existing revision."""
    all_revisions = {m["revision"] for m in migrations}
    orphans: list[str] = []
    for m in migrations:
        for dep in m["down_revisions"]:
            if dep not in all_revisions:
                orphans.append(f"{m['file']}: down_revision '{dep}' does not exist")
    assert not orphans, "\n".join(orphans)


def test_single_head(migrations):
    """There must be exactly one head revision (no unmerged branches)."""
    all_revisions = {m["revision"] for m in migrations}
    children: dict[str, list[str]] = {rev: [] for rev in all_revisions}
    for m in migrations:
        for dep in m["down_revisions"]:
            if dep in children:
                children[dep].append(m["revision"])

    heads = [rev for rev, kids in children.items() if not kids]
    assert len(heads) > 0, "No head revision found (cyclic dependency?)"

    if len(heads) > 1:
        seen = {m["revision"]: m["file"] for m in migrations}
        details = ", ".join(f"'{h}' ({seen.get(h, '?')})" for h in sorted(heads))
        pytest.fail(
            f"Multiple heads detected ({len(heads)}): {details}. "
            f"Create a merge migration to resolve."
        )


def test_connected_dag(migrations):
    """All revisions must be reachable from the head (connected graph)."""
    all_revisions = {m["revision"] for m in migrations}
    children: dict[str, list[str]] = {rev: [] for rev in all_revisions}
    for m in migrations:
        for dep in m["down_revisions"]:
            if dep in children:
                children[dep].append(m["revision"])

    heads = [rev for rev, kids in children.items() if not kids]
    if len(heads) != 1:
        pytest.skip("Cannot verify DAG connectivity without a single head")

    rev_to_deps = {m["revision"]: m["down_revisions"] for m in migrations}
    visited: set[str] = set()
    stack = [heads[0]]
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        for dep in rev_to_deps.get(current, ()):
            stack.append(dep)

    unreachable = all_revisions - visited
    if unreachable:
        seen = {m["revision"]: m["file"] for m in migrations}
        details = ", ".join(f"'{r}' ({seen.get(r, '?')})" for r in sorted(unreachable))
        pytest.fail(f"{len(unreachable)} unreachable revision(s): {details}")


def test_has_base_migration(migrations):
    """At least one migration must have no down_revision (the root)."""
    bases = [m for m in migrations if not m["down_revisions"]]
    assert bases, "No base migration found (every migration has a down_revision)"


def _sole_head(migrations) -> str:
    """Return the single head revision, failing if there is not exactly one."""
    all_revisions = {m["revision"] for m in migrations}
    children: dict[str, list[str]] = {rev: [] for rev in all_revisions}
    for m in migrations:
        for dep in m["down_revisions"]:
            if dep in children:
                children[dep].append(m["revision"])
    heads = [rev for rev, kids in children.items() if not kids]
    assert len(heads) == 1, f"expected exactly one head, found {sorted(heads)}"
    return heads[0]


def test_squash_metadata_matches_history(migrations):
    """The squash compatibility constants must stay in sync with the real history.

    ``_reconcile_pre_squash_revision`` trusts exactly two constants.  If either drifts
    from the actual Alembic script directory, existing deployments could fail to
    boot (or heal to the wrong marker), so pin them here:

    - ``BASELINE_REVISION`` must be the single ROOT of the current history
      (the squashed baseline). Post-squash migrations chain on top of it, so
      the head moves to baseline+N over time — ``_reconcile_pre_squash_revision``
      deliberately stamps the *baseline* (not ``head``) so those pending
      migrations still run after the auto-heal.
    - ``PRE_SQUASH_FINAL_HEAD`` must NOT exist in the current history (it was
      deleted by the squash) and must differ from the baseline — otherwise the
      auto-heal decision is meaningless.
    """
    from app.core._pre_squash_revisions import (
        BASELINE_REVISION,
        PRE_SQUASH_FINAL_HEAD,
    )

    all_revisions = {m["revision"] for m in migrations}
    # Single-head invariant still holds (also enforced by test_single_head).
    _sole_head(migrations)

    roots = [m["revision"] for m in migrations if not m["down_revisions"]]
    assert roots == [BASELINE_REVISION], (
        f"BASELINE_REVISION '{BASELINE_REVISION}' must be the single root of "
        f"the Alembic history; found root(s) {sorted(roots)}. Update "
        "app/core/_pre_squash_revisions.py."
    )
    assert PRE_SQUASH_FINAL_HEAD != BASELINE_REVISION, (
        "PRE_SQUASH_FINAL_HEAD must differ from BASELINE_REVISION."
    )
    assert PRE_SQUASH_FINAL_HEAD not in all_revisions, (
        f"PRE_SQUASH_FINAL_HEAD '{PRE_SQUASH_FINAL_HEAD}' still exists in the "
        "current history; it must be a deleted pre-squash revision."
    )


# ---------------------------------------------------------------------------
# Lock safety (2026-07-05 production outage post-mortem)
#
# ``ALTER TABLE`` needs a brief ``ACCESS EXCLUSIVE`` lock even for
# metadata-only DDL.  During a rolling deploy, previous-version pods hold
# long-lived open transactions (agentic loops keep DB sessions open for
# minutes) whose ``ACCESS SHARE`` locks block the ALTER; PostgreSQL queues
# fairly, so every subsequent reader queues behind the blocked DDL and the
# lock queue never empties.  Without a ``lock_timeout`` the migration wedges
# startup; with one it fails fast (SQLSTATE 55P03) and the startup runner
# (``app/core/migrations.py``) retries with backoff.
#
# There is NO cold table: ``platform_settings`` — a singleton row — took
# production down exactly this way (migration ``p1m2c3s4v5r6``, 2026-07-05).
#
# This test makes the safety belt machine-enforced: every migration that
# emits lock-taking DDL must reference ``lock_timeout`` — in practice by
# calling ``set_lock_timeout``/``terminate_lock_holders`` from
# ``app.core.migration_ddl`` (the canonical recipe) or by setting
# ``SET LOCAL lock_timeout`` directly; ``create_index_in_place`` sets it for
# an index.  ``CREATE/DROP INDEX CONCURRENTLY`` is not lock-taking here: it
# waits on snapshots, not on a lock, and a new migration may not run it at all
# (``test_no_new_migration_builds_an_index_concurrently``).
#
# Migrations that predate the rule are grandfathered below.  DO NOT add new
# entries to the grandfather list — fix the migration instead (see
# dev-docs/reference/migrations-safety.md).
# ---------------------------------------------------------------------------

_LOCK_TAKING_RE = re.compile(
    r"\bALTER\s+TABLE\b|\bDROP\s+TABLE\b|\bALTER\s+TYPE\b"
    r"|op\.(add_column|drop_column|alter_column"
    r"|drop_table|rename_table|create_unique_constraint|create_foreign_key"
    r"|drop_constraint|create_primary_key)\b",
    re.I,
)

# Plain (non-CONCURRENTLY) index DDL also takes contended locks.
_PLAIN_INDEX_RE = re.compile(
    r"\b(CREATE|DROP)\s+(UNIQUE\s+)?INDEX\b(?!\s+CONCURRENTLY)", re.I
)

# Alembic index ops (``op.create_index`` / ``op.drop_index``) are handled
# separately from ``_LOCK_TAKING_RE``: an in-place build takes a contended
# lock, while the ``postgresql_concurrently=True`` variant waits on snapshots
# instead (banned in new migrations, see above).  The exemption is
# file-scoped on purpose — this guard is presence-based, and raw
# ``CREATE/DROP INDEX`` SQL is still caught by ``_PLAIN_INDEX_RE`` regardless.
_ALEMBIC_INDEX_OP_RE = re.compile(r"op\.(create_index|drop_index)\b")
_ALEMBIC_CONCURRENT_KWARG_RE = re.compile(
    r"postgresql_concurrently\s*=\s*True"
)

# A FOREIGN KEY takes a SHARE ROW EXCLUSIVE lock on the table it REFERENCES,
# even when it is declared inline in a brand-new table: every writer of the
# referenced table then queues behind the DDL.  So a CREATE TABLE carrying a
# foreign key is lock-taking DDL on an existing (usually hot) table.
_CREATE_TABLE_RE = re.compile(r"op\.create_table\(|\bCREATE\s+TABLE\b", re.I)
_FOREIGN_KEY_RE = re.compile(r"\bForeignKey(?:Constraint)?\(|\bREFERENCES\b", re.I)


def _code_only(source: str) -> str:
    """*source* with its comments and bare string statements blanked out.

    Both halves of the lock-safety guard read code, never prose: a comment
    explaining why a migration needs no ``lock_timeout`` must not be what
    satisfies the check, and a docstring describing an ``ALTER TABLE`` the
    migration does not run must not trip it.  Offsets are preserved (blanked
    characters become spaces) so the regexes see the code exactly as written.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    docstring_starts = {
        (node.value.lineno, node.value.col_offset)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }
    rows = [list(line) for line in source.splitlines(keepends=True)]
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        is_prose = token.type == tokenize.COMMENT or (
            token.type == tokenize.STRING and token.start in docstring_starts
        )
        if not is_prose:
            continue
        (start_row, start_col), (end_row, end_col) = token.start, token.end
        for row_number in range(start_row, end_row + 1):
            row = rows[row_number - 1]
            first = start_col if row_number == start_row else 0
            last = end_col if row_number == end_row else len(row)
            for col in range(first, min(last, len(row))):
                if row[col] != "\n":
                    row[col] = " "
    return "".join("".join(row) for row in rows)

# Migrations merged before the lock-safety rule became mandatory
# (2026-07-05).  Frozen baseline: entries may only be removed, never added.
# Machine-enforced by ``test_lock_safety_grandfather_list_only_shrinks``:
# every entry must exist on disk (deleting a migration file forces its entry
# out) AND the list may never exceed ``_LOCK_SAFETY_GRANDFATHER_MAX``
# (grandfathering a NEW migration fails the build).
#
# Emptied by the squash: every grandfathered migration was deleted when
# the history was collapsed into a single baseline, so no legacy entries
# remain.  The list must stay empty — a new migration with lock-taking DDL is
# fixed with the canonical recipe (``app.core.migration_ddl``), never
# grandfathered.
_LOCK_SAFETY_GRANDFATHERED: frozenset[str] = frozenset()

# Frozen baseline size of the grandfather list.  The squash deleted every
# grandfathered migration, so the list is now empty and frozen at 0: any
# addition fails the build — a NEW migration can never be hidden by
# grandfathering it.
_LOCK_SAFETY_GRANDFATHER_MAX = 0


def _emits_lock_taking_ddl(source: str) -> bool:
    """Heuristic: does this migration emit DDL that takes contended locks?

    Raw ``ALTER TABLE`` / ``DROP TABLE`` / ``ALTER TYPE`` SQL, the
    lock-taking Alembic ops, plain (non-CONCURRENTLY) index DDL and a
    ``CREATE TABLE`` carrying a foreign key all count.  Alembic index ops are
    exempt when the file opts into ``postgresql_concurrently=True`` — the
    concurrent build is the lock-safe idiom and must NOT run under a
    ``lock_timeout``.  Comments and docstrings are not read.
    """
    code = _code_only(source)
    if _LOCK_TAKING_RE.search(code) or _PLAIN_INDEX_RE.search(code):
        return True
    if _CREATE_TABLE_RE.search(code) and _FOREIGN_KEY_RE.search(code):
        return True
    return bool(
        _ALEMBIC_INDEX_OP_RE.search(code)
        and not _ALEMBIC_CONCURRENT_KWARG_RE.search(code)
    )


def _sets_lock_timeout(source: str) -> bool:
    """Does the migration's CODE set the ``lock_timeout`` belt?

    The canonical helpers (``set_lock_timeout`` / ``terminate_lock_holders``
    are called, so their names are in the code) or an explicit
    ``SET LOCAL lock_timeout`` statement both count; a comment or a docstring
    naming the belt does not.
    """
    return "lock_timeout" in _code_only(source).lower()


def test_lock_taking_ddl_sets_lock_timeout():
    """Every NEW migration with lock-taking DDL must set a lock_timeout belt.

    Compliance = the file's CODE references ``lock_timeout`` — either through
    the canonical helpers (``from app.core.migration_ddl import
    set_lock_timeout, terminate_lock_holders``) or an explicit
    ``SET LOCAL lock_timeout``.  Presence-based on purpose: the goal is to
    make it impossible to merge a migration whose author never *thought*
    about lock contention.  A comment explaining why the belt is not needed
    does not count (three migrations passed that way).
    """
    offenders: list[str] = []
    for f in sorted(VERSIONS_DIR.glob("*.py")):
        if (
            f.name.startswith("__")
            or f.name in _LOCK_SAFETY_GRANDFATHERED
            or f.name in _BASELINE_REVISIONS
        ):
            continue
        source = f.read_text(encoding="utf-8")
        if _emits_lock_taking_ddl(source) and not _sets_lock_timeout(source):
            offenders.append(f.name)

    assert not offenders, (
        "Migration(s) emit lock-taking DDL without a lock_timeout safety "
        "belt (this exact gap took production down on 2026-07-05):\n"
        + "\n".join(f"  - {o}" for o in offenders)
        + "\n\nFix: follow the canonical recipe from dev-docs/reference/migrations-safety.md:\n"
        "  1. idempotency probe + early return\n"
        "  2. terminate_lock_holders(conn, <table>)   # app.core.migration_ddl\n"
        "  3. set_lock_timeout(conn)                  # app.core.migration_ddl\n"
        "  4. guarded DDL (IF NOT EXISTS / IF EXISTS)\n"
        "(An index: create_index_in_place() inside an autocommit_block sets "
        "the belt itself.)\n"
        "Do NOT add new entries to the grandfather list."
    )


# ---------------------------------------------------------------------------
# No concurrent index DDL in a migration body
#
# A migration body runs at startup, under the migration advisory lock, while
# the previous pods still serve. ``CREATE/DROP INDEX CONCURRENTLY`` waits for
# every transaction holding an older snapshot, in the whole database: the
# sibling workers queued on that very lock, and any long-lived session of the
# old pods. It may never finish, and the rollout hangs with it (the
# ``u5715sig01`` incident, 2026-10-12: 23 minutes, the worker waiting for the
# schema). The startup bootstrap learned it first
# (``app/core/migrations.py``): plain, guarded index DDL under the canonical
# recipe. These migrations predate the rule; the list may only shrink.
# ---------------------------------------------------------------------------

_CONCURRENT_INDEX_RE = re.compile(r"\bCONCURRENTLY\b|postgresql_concurrently\s*=\s*True", re.I)

_CONCURRENT_INDEX_GRANDFATHERED: frozenset[str] = frozenset({
    "a1paus3198_add_assignment_pause_provenance.py",
    "a2a6delegidx_index_sub_agent_parent_run.py",
    "a4732signin1_add_audit_log_sign_in_index.py",
    "a7f3run0001_add_runners.py",
    "a7f3run0002_add_runner_machine_id.py",
    "b2r7rep2720_add_reports.py",
    "c2f7sk1ll2628_add_skill_private_source_columns.py",
    "d1f9flw1909_add_flows.py",
    "d4e5ushr1881_add_per_user_sharing_columns.py",
    "e2232seedslug1_add_builtin_slug_to_datasets_and_evaluations.py",
    "e2c4flwrun2_add_flow_runs.py",
    "e3a9shr0439_add_conversation_sharing.py",
    "e3t9tpl2636_add_template_containers.py",
    "e5f7flwevt1_add_flow_events.py",
    "f1fail3128_add_failure_cause_columns.py",
    "f1sha2dedup01_add_file_attachment_sha256.py",
    "f2runix5258_index_file_attachments_assignment_run_id.py",
    "f3nova00rule_add_nova_rules.py",
    "f7p1res2637_add_presentations.py",
    "g1novasrc00_add_nova_rule_sources.py",
    "i7con1939005_investigation_continuation.py",
    "j4p3358collab_add_presentation_collaboration.py",
    "k5p3358studio_add_conversation_presentation_id.py",
    "m1mem516001_add_flow_events_memory_id_index.py",
    "m5688sup01_memory_supersession.py",
    "o2oapi00001_add_integration_openapi_specs.py",
    "r1rxn5511001_reaction_feedback.py",
    "r4244gaveup01_add_runner_command_given_up_at.py",
    "r5140relay01_add_relays.py",
    "s5459swi001_add_scheduled_work_items.py",
    "w2wsp3314002_workspace_conversations.py",
    "w3wsp3314003_workspace_tool_scope.py",
    "w4wsp3314004_workspace_shared_identity.py",
})
_CONCURRENT_INDEX_GRANDFATHER_MAX = 33


def test_no_new_migration_builds_an_index_concurrently():
    """A NEW migration never runs ``CREATE/DROP INDEX CONCURRENTLY``.

    Its body runs under the migration advisory lock during a rolling deploy;
    a concurrent build there waits on transactions that cannot end, and the
    rollout hangs. Build the index in place instead - ``create_index_in_place``
    inside an ``autocommit_block`` (``DROP INDEX IF EXISTS`` behind the
    canonical recipe) - or leave it out.
    Comments and docstrings are not read.
    """
    offenders = [
        f.name
        for f in sorted(VERSIONS_DIR.glob("*.py"))
        if not f.name.startswith("__")
        and f.name not in _CONCURRENT_INDEX_GRANDFATHERED
        and f.name not in _BASELINE_REVISIONS
        and _CONCURRENT_INDEX_RE.search(_code_only(f.read_text(encoding="utf-8")))
    ]
    assert not offenders, (
        "Migration(s) build or drop an index CONCURRENTLY - this hung a production "
        "rollout on 2026-10-12 (u5715sig01):\n"
        + "\n".join(f"  - {o}" for o in offenders)
        + "\n\nA migration body runs under the migration advisory lock while the old "
        "pods still serve; a concurrent build waits for every older transaction in "
        "the database and may never finish. Build it in place with create_index_in_place() "
        "inside op.get_context().autocommit_block(), drop it with DROP INDEX IF EXISTS "
        "behind terminate_lock_holders + set_lock_timeout (app.core.migration_ddl). Do "
        "NOT add the file to the grandfather list."
    )


def test_the_concurrent_index_grandfather_list_only_shrinks():
    existing = {f.name for f in VERSIONS_DIR.glob("*.py")}
    stale = sorted(_CONCURRENT_INDEX_GRANDFATHERED - existing)
    assert not stale, f"Grandfathered migrations that no longer exist (remove them): {stale}"
    assert len(_CONCURRENT_INDEX_GRANDFATHERED) <= _CONCURRENT_INDEX_GRANDFATHER_MAX, (
        "The concurrent-index grandfather list grew: fix the new migration instead. "
        "When removing entries, lower _CONCURRENT_INDEX_GRANDFATHER_MAX to match."
    )


def test_the_concurrent_index_tripwire_reads_code_only():
    assert _CONCURRENT_INDEX_RE.search(_code_only('op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (c)")'))
    assert _CONCURRENT_INDEX_RE.search(_code_only("op.create_index('i', 't', ['c'], postgresql_concurrently=True)"))
    assert not _CONCURRENT_INDEX_RE.search(_code_only('"""Never CONCURRENTLY here."""\n# nor CONCURRENTLY\nx = 1'))
    assert not _CONCURRENT_INDEX_RE.search(_code_only('op.execute("CREATE INDEX IF NOT EXISTS i ON t (c)")'))


def test_lock_safety_grandfather_list_only_shrinks():
    """The grandfather list may only ever shrink. Two enforcement layers:

    1. Every entry must exist on disk — deleting a migration file forces
       its grandfather entry to be removed.
    2. The list may never exceed its frozen baseline size
       (``_LOCK_SAFETY_GRANDFATHER_MAX``) — a NEW migration cannot be
       hidden by adding it to the list, because any addition without at
       least a matching removal fails the build.
    """
    existing = {f.name for f in VERSIONS_DIR.glob("*.py")}
    stale = sorted(_LOCK_SAFETY_GRANDFATHERED - existing)
    assert not stale, (
        "Grandfather entries with no matching migration file (remove them "
        "from _LOCK_SAFETY_GRANDFATHERED):\n"
        + "\n".join(f"  - {s}" for s in stale)
    )
    assert len(_LOCK_SAFETY_GRANDFATHERED) <= _LOCK_SAFETY_GRANDFATHER_MAX, (
        f"The lock-safety grandfather list grew "
        f"({len(_LOCK_SAFETY_GRANDFATHERED)} > "
        f"{_LOCK_SAFETY_GRANDFATHER_MAX}). It is frozen at its 2026-07-05 "
        "baseline — fix the new migration with the canonical recipe from "
        "app.core.migration_ddl instead of grandfathering it. When removing "
        "entries, lower _LOCK_SAFETY_GRANDFATHER_MAX to match."
    )


def test_emits_lock_taking_ddl_heuristic():
    """Pin the heuristic's classification of the important DDL shapes."""
    # Lock-taking: raw SQL and Alembic ops.
    assert _emits_lock_taking_ddl('op.execute("ALTER TABLE t ADD COLUMN c TEXT")')
    assert _emits_lock_taking_ddl("op.add_column('t', sa.Column('c', sa.Text()))")
    assert _emits_lock_taking_ddl('op.execute("ALTER TYPE e ADD VALUE \'v\'")')
    # Plain index DDL is lock-taking; CONCURRENTLY is exempt.
    assert _emits_lock_taking_ddl('op.execute("CREATE INDEX IF NOT EXISTS i ON t (c)")')
    assert _emits_lock_taking_ddl('op.execute("DROP INDEX IF EXISTS i")')
    assert not _emits_lock_taking_ddl(
        'op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (c)")'
    )
    assert not _emits_lock_taking_ddl(
        'op.execute("DROP INDEX CONCURRENTLY IF EXISTS i")'
    )
    # Alembic index ops: in-place builds are lock-taking, the
    # postgresql_concurrently=True variant is exempt.
    assert _emits_lock_taking_ddl("op.create_index('i', 't', ['c'])")
    assert _emits_lock_taking_ddl("op.drop_index('i', table_name='t')")
    assert not _emits_lock_taking_ddl(
        "op.create_index('i', 't', ['c'], postgresql_concurrently=True)"
    )
    # Data-only migrations take no contended lock.
    assert not _emits_lock_taking_ddl('op.execute("UPDATE t SET c = 1")')
    assert not _emits_lock_taking_ddl("op.bulk_insert(table, rows)")
    # A foreign key locks the table it references, inline in a new table too.
    assert _emits_lock_taking_ddl(
        "op.create_table('t', sa.Column('user_id', sa.Uuid(), "
        "sa.ForeignKey('users.id')))"
    )
    assert _emits_lock_taking_ddl(
        'op.execute("CREATE TABLE IF NOT EXISTS t (u UUID REFERENCES users(id))")'
    )
    assert not _emits_lock_taking_ddl(
        "op.create_table('t', sa.Column('id', sa.Uuid(), primary_key=True))"
    )
    # Prose is not DDL.
    assert not _emits_lock_taking_ddl("# no ALTER TABLE here\nop.bulk_insert(t, rows)")
    assert not _emits_lock_taking_ddl('"""Unlike an ALTER TABLE, ..."""\nx = 1')


def test_only_code_satisfies_the_lock_timeout_belt():
    """A comment or a docstring naming the belt is not the belt."""
    assert _sets_lock_timeout("set_lock_timeout(conn)")
    assert _sets_lock_timeout('op.execute("SET LOCAL lock_timeout = \'5s\'")')
    assert not _sets_lock_timeout(
        "# No `terminate_lock_holders` / `set_lock_timeout` here\nop.create_table('t')"
    )
    assert not _sets_lock_timeout('"""Built outside the lock_timeout belt."""\nx = 1')


# --- Rule 7: typed binds -------------------------------------------------
#
# asyncpg prepares every statement, so PostgreSQL must infer ONE type for each
# ``$n``. A parameter compared with a single column takes that column's type;
# the same parameter used twice (a select list and a varchar comparison, as
# ``s5251domset01`` did before #5312) or alone in a select list has no single
# type and the statement fails with AmbiguousParameterError /
# IndeterminateDatatypeError, at startup, in production only when the source
# rows exist (#5311). A bare bind passed straight to an overloaded or
# polymorphic function (``to_jsonb(:p)``, ``coalesce(:p, ...)``) has no single
# type either (#5335). The tripwire reads every string of every migration
# through the AST and fails on such a bare bind.

_SQL_RE = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
_BIND_RE = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)\b")
_QUOTED_RE = re.compile(r"'(?:[^']|'')*'")
_OVERLOADED_FUNCTIONS = frozenset(
    {
        "TO_JSONB",
        "TO_JSON",
        "JSONB_BUILD_OBJECT",
        "JSONB_BUILD_ARRAY",
        "JSON_BUILD_OBJECT",
        "COALESCE",
        "NULLIF",
        "GREATEST",
        "LEAST",
        "FORMAT",
    }
)
_CALLEE_RE = re.compile(r"([A-Za-z_]\w*)\s*$")


def _sql_strings(source: str) -> list[tuple[int, str]]:
    """Every string literal and f-string of ``source`` that reads as SQL, docstrings left out."""
    tree = ast.parse(source)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    found: list[tuple[int, str]] = []
    inner: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                inner.add(id(value))
                parts.append(value.value if isinstance(value, ast.Constant) else "x")
            text = "".join(str(p) for p in parts)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            text = node.value
        else:
            continue
        if id(node) not in inner and _SQL_RE.search(text):
            found.append((node.lineno, text))
    return found


def _select_list_spans(sql: str, depth: list[int]) -> list[tuple[int, int]]:
    """The spans between each SELECT and the FROM (or closing parenthesis) of its own level."""
    spans = []
    for match in re.finditer(r"\bSELECT\b", sql, re.IGNORECASE):
        level, end = depth[match.start()], match.end()
        while end < len(sql) and depth[end] >= level:
            if (
                depth[end] == level
                and re.match(r"FROM\b", sql[end:], re.IGNORECASE)
                and not (sql[end - 1].isalnum() or sql[end - 1] == "_")
            ):
                break
            end += 1
        spans.append((match.end(), end))
    return spans


def _in_overloaded_call(text: str, depth: list[int], position: int) -> bool:
    """Whether ``position`` is a direct argument of a function in _OVERLOADED_FUNCTIONS."""
    level = depth[position]
    opener = position - 1
    while opener >= 0 and not (text[opener] == "(" and depth[opener] == level - 1):
        opener -= 1
    if opener < 0:
        return False
    callee = _CALLEE_RE.search(text[:opener])
    return bool(callee) and callee.group(1).upper() in _OVERLOADED_FUNCTIONS


def _untyped_binds(sql: str) -> list[str]:
    """Bare binds used twice in one statement, sitting in a select list or passed to an overloaded function."""
    text = _QUOTED_RE.sub(lambda m: " " * len(m.group()), sql)
    depth, level = [], 0
    for char in text:
        depth.append(level)
        level += {"(": 1, ")": -1}.get(char, 0)
    depth.append(level)
    binds = list(_BIND_RE.finditer(text))
    counts: dict[str, int] = {}
    for bind in binds:
        counts[bind.group(1)] = counts.get(bind.group(1), 0) + 1
    spans = _select_list_spans(text, depth)
    bare = []
    for bind in binds:
        before = re.sub(r"\s+", "", text[max(0, bind.start() - 10) : bind.start()]).upper()
        if before.endswith("CAST(") or text[bind.end() : bind.end() + 2] == "::":
            continue
        in_select = any(start <= bind.start() < end and depth[bind.start()] == depth[start] for start, end in spans)
        if counts[bind.group(1)] > 1 or in_select or _in_overloaded_call(text, depth, bind.start()):
            bare.append(bind.group(1))
    return sorted(set(bare))


def test_raw_sql_binds_are_typed():
    """Rule 7: a bind PostgreSQL cannot type from one column carries CAST(:p AS <type>)."""
    offenders = []
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        if path.name in _BASELINE_REVISIONS:
            continue
        for line, sql in _sql_strings(path.read_text(encoding="utf-8")):
            names = _untyped_binds(sql)
            if names:
                offenders.append(f"{path.name}:{line}: {', '.join(':' + n for n in names)}")
    assert not offenders, (
        "Raw SQL binds with no single type (rule 7 of dev-docs/reference/migrations-safety.md): write "
        "CAST(:p AS <type>) on each use, as asyncpg fails the migration at startup otherwise (#5311):\n  "
        + "\n  ".join(offenders)
    )


def test_untyped_bind_heuristic():
    """Pin the heuristic on the #5311 statement and the shapes it must leave alone."""
    before_5312 = (
        "INSERT INTO inventory_entries (id, kind) SELECT gen_random_uuid(), :kind FROM organization_profiles p "
        "WHERE NOT EXISTS (SELECT 1 FROM inventory_entries x WHERE x.kind = :kind)"
    )
    assert _untyped_binds(before_5312) == ["kind"]
    assert _untyped_binds(before_5312.replace(":kind", "CAST(:kind AS text)")) == []
    assert _untyped_binds("SELECT :a") == ["a"]
    assert _untyped_binds("SELECT :a::text") == []
    assert _untyped_binds("UPDATE t SET a = :a WHERE id = :id") == []
    assert _untyped_binds("SELECT id FROM t WHERE a = :a AND b IN (SELECT b FROM u WHERE c = :c)") == []
    assert _untyped_binds("UPDATE t SET a = :v, b = :v") == ["v"]
    assert _untyped_binds("SELECT 'a :literal' FROM t WHERE x = :x") == []
    assert _untyped_binds("SELECT x::jsonb FROM t") == []
    # #5335: a single bare bind passed straight to an overloaded function.
    assert _untyped_binds("UPDATE t SET d = to_jsonb(:d) WHERE id = :id") == ["d"]
    assert _untyped_binds("UPDATE t SET d = to_json(:d) WHERE id = :id") == ["d"]
    assert _untyped_binds("UPDATE t SET d = jsonb_build_object('k', :v) WHERE id = :id") == ["v"]
    assert _untyped_binds("UPDATE t SET d = jsonb_build_array(:v) WHERE id = :id") == ["v"]
    assert _untyped_binds("UPDATE t SET d = json_build_object('k', :v) WHERE id = :id") == ["v"]
    assert _untyped_binds("UPDATE t SET n = COALESCE(n, :n) WHERE id = :id") == ["n"]
    assert _untyped_binds("UPDATE t SET n = nullif(:n, '') WHERE id = :id") == ["n"]
    assert _untyped_binds("UPDATE t SET n = greatest(n, :n), m = least(m, :m) WHERE id = :id") == ["m", "n"]
    assert _untyped_binds("UPDATE t SET s = format('%s', :s) WHERE id = :id") == ["s"]
    assert _untyped_binds("UPDATE t SET d = to_jsonb(CAST(:d AS text)) WHERE id = :id") == []
    assert _untyped_binds("UPDATE t SET d = jsonb_build_object('k', :v::int) WHERE id = :id") == []
    assert _untyped_binds("UPDATE t SET n = coalesce((SELECT n FROM u WHERE u.id = :u), 0) WHERE id = :id") == []
    assert _untyped_binds("UPDATE t SET n = lower(:n) WHERE id = :id") == []
    assert _untyped_binds("UPDATE t SET n = my_coalesce(:n) WHERE id = :id") == []
    assert _sql_strings('def f():\n    """SELECT :doc"""\n    q = f"UPDATE {t} SET a = :v, b = :v"\n') == [
        (3, "UPDATE x SET a = :v, b = :v")
    ]


# --- Rule 9: data migrations are tested on rows ---------------------------
#
# A migration that copies or rewrites rows does nothing on empty tables, so the
# Migrations (Alembic) job never prepares its statements on the shape production
# feeds them (#5311: ``s5251domset01`` passed CI and stopped production). Each
# such migration is named (revision id or file stem) by a PostgreSQL test of
# ``backend/tests`` (a file that opens ``scratch_database``) that runs it on
# rows. The migrations older than the rule are listed in
# ``tests/data/data_migrations_without_rows_test.txt``; the list only shrinks.

_DATA_SQL_RE = re.compile(r"\bINSERT\s+INTO\b[\s\S]*?\bSELECT\b|\bUPDATE\s+\w+[\s\S]*?\bSET\b", re.IGNORECASE)
_TESTS_DIR = Path(__file__).resolve().parent
_WITHOUT_ROWS_TEST = _TESTS_DIR / "data" / "data_migrations_without_rows_test.txt"
#: The seeded replay names ``s5251domset01`` as its example, not as a test of it.
_NOT_A_ROWS_TEST = frozenset({"test_migration_replay_seeded.py"})
_DATA_MIGRATION_GRANDFATHER_MAX = 82


def _copies_rows(source: str) -> bool:
    return any(_DATA_SQL_RE.search(sql) for _line, sql in _sql_strings(source))


def _grandfathered() -> list[str]:
    lines = _WITHOUT_ROWS_TEST.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def _postgres_test_corpus() -> str:
    texts = []
    for path in sorted(_TESTS_DIR.rglob("test_*.py")):
        if path.name in _NOT_A_ROWS_TEST:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "scratch_database" in text:
            texts.append(text)
    return "\n".join(texts)


def _named_in(corpus: str, path: Path) -> bool:
    revision = str(parse_migration(path)["revision"])
    return bool(re.search(rf"\b({re.escape(revision)}|{re.escape(path.stem)})\b", corpus))


def test_data_migrations_are_tested_on_rows():
    """Rule 9: a migration whose raw SQL copies or rewrites rows ships a PostgreSQL test naming it."""
    corpus = _postgres_test_corpus()
    allowed = set(_grandfathered())
    missing = [
        path.name
        for path in sorted(VERSIONS_DIR.glob("*.py"))
        if path.name not in _BASELINE_REVISIONS
        and path.name not in allowed
        and _copies_rows(path.read_text(encoding="utf-8"))
        and not _named_in(corpus, path)
    ]
    assert not missing, (
        "Data migrations with no PostgreSQL test on rows (rule 9 of dev-docs/reference/migrations-safety.md): "
        "add a test that opens scratch_database, writes source rows and runs the revision (see "
        "tests/test_s5251domset01_copies_rows_postgres.py):\n  " + "\n  ".join(missing)
    )


def test_the_data_migration_grandfather_list_only_shrinks():
    listed = _grandfathered()
    assert len(listed) == len(set(listed)), "duplicate entries in the grandfather list"
    gone = sorted(name for name in listed if not (VERSIONS_DIR / name).is_file())
    assert not gone, f"listed migrations that no longer exist: {gone}"
    corpus = _postgres_test_corpus()
    tested = [name for name in listed if _named_in(corpus, VERSIONS_DIR / name)]
    assert not tested, f"now tested on rows, remove them from {_WITHOUT_ROWS_TEST.name}: {tested}"
    assert len(listed) <= _DATA_MIGRATION_GRANDFATHER_MAX


def test_copies_rows_heuristic():
    assert _copies_rows('X = """INSERT INTO a (id) SELECT id FROM b"""')
    assert _copies_rows('op.execute("UPDATE t SET a = 1 WHERE b IS NULL")')
    assert not _copies_rows('op.execute("SELECT 1 FROM information_schema.tables WHERE table_name = :n")')
    assert not _copies_rows('op.execute("INSERT INTO t (a) VALUES (1)")')
    assert not _copies_rows('def f():\n    """UPDATE t SET a = 1"""\n')
