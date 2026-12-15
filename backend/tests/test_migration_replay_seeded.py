"""The migration replay: the previous release's database, seeded, upgraded to head, down and up again.

Production upgrades a database full of rows, through asyncpg; CI's other migration
steps upgrade empty tables, where a data migration copies nothing and a statement
asyncpg cannot prepare on real rows never runs (``s5251domset01`` stopped
production at startup that way). This test runs the path production runs, on rows:

1. a scratch database is upgraded to the previous release's head (the migration
   files of the latest release tag, ``MIGRATION_REPLAY_RELEASED_FILES``; without
   them, ``DEFAULT_REPLAY_DEPTH`` revisions under head);
2. every table of that schema gets one row, the organization profiles every field
   filled (``tests/migration_replay.py``);
3. the database is upgraded to head through ``env.py`` and asyncpg, then
   downgraded back to the release and upgraded to head again.

Any migration error fails it. It runs in CI's Migrations (Alembic) job, which sets
``MIGRATION_REPLAY_DATABASE_URL``; elsewhere it is skipped (it needs PostgreSQL
with pgvector and a few minutes).
"""

from __future__ import annotations

import asyncio
import os
import pathlib

import pytest
import sqlalchemy as sa
from tests.migration_replay import (DEFAULT_REPLAY_DEPTH, release_heads,
                                    seed_every_table)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("MIGRATION_REPLAY_DATABASE_URL"),
        reason="the migration replay runs in CI's Migrations (Alembic) job (MIGRATION_REPLAY_DATABASE_URL)",
    ),
]

#: Tables the replay must have seeded when the starting schema holds them: the rows the data migrations read.
_MUST_SEED = ("organizations", "organization_profiles")


def _config():
    from app.core.migrations import _build_alembic_config

    return _build_alembic_config()


def _script():
    from alembic.script import ScriptDirectory

    return ScriptDirectory.from_config(_config())


def _starting_heads() -> list[str]:
    script = _script()
    head = script.get_current_head()
    listed = os.environ.get("MIGRATION_REPLAY_RELEASED_FILES", "")
    if listed and pathlib.Path(listed).is_file():
        released = [
            pathlib.Path(line.strip()).name for line in pathlib.Path(listed).read_text().splitlines() if line.strip()
        ]
        revisions = {r.revision: tuple(r._all_down_revisions) for r in script.walk_revisions()}
        files = {r.revision: pathlib.Path(r.path).name for r in script.walk_revisions()}
        heads = release_heads(revisions, files, released)
        if heads and heads != [head]:
            return heads
    revision = script.get_revision(head)
    for _ in range(DEFAULT_REPLAY_DEPTH):
        if not revision.down_revision:
            break
        parent = revision.down_revision
        revision = script.get_revision(parent if isinstance(parent, str) else parent[0])
    return [revision.revision]


async def _alembic(action: str, target: str) -> None:
    from alembic import command

    run = command.upgrade if action == "upgrade" else command.downgrade
    await asyncio.to_thread(run, _config(), target)


async def _version(engine) -> set[str]:
    async with engine.connect() as conn:
        return set((await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalars())


def test_the_seeded_profile_fills_the_lists_the_data_migrations_copy():
    from tests.migration_replay import full_profile

    profile = full_profile()
    for key in ("primary_assets", "software", "shipped_products", "assets_exposure", "asset_groups"):
        assert profile.get(key), key
    for key in ("signal_sources", "prioritization_policy", "case_attention", "owned_domains"):
        assert key in profile, key


async def test_the_previous_release_seeded_upgrades_to_head_and_back(monkeypatch):
    from app.core import config as config_module
    from tests.scratch_database import scratch_database

    starting = _starting_heads()
    head = _script().get_current_head()
    async with scratch_database(
        "migreplay",
        tables=(),
        extensions=("vector",),
        refuse_other_databases=True,
        base_url=os.environ["MIGRATION_REPLAY_DATABASE_URL"],
    ) as db:
        engine = db.engine
        # ``env.py`` always takes its URL from the settings: asyncpg, as production.
        monkeypatch.setattr(config_module.settings, "database_url", db.url)
        for target in starting:
            await _alembic("upgrade", target)
        assert await _version(engine) == set(starting)

        async with engine.begin() as conn:
            report = await conn.run_sync(seed_every_table)
        print(f"replay from {starting}: seeded {len(report.rows)} table(s); no row fits: {report.refused}")  # noqa: T201 - the CI step log names what was not seeded
        missing = {name: report.refused[name] for name in _MUST_SEED if name in report.refused}
        assert not missing, f"the replay could not seed the rows the data migrations read: {missing}"

        await _alembic("upgrade", "head")
        assert await _version(engine) == {head}

        for target in starting:
            await _alembic("downgrade", target)
        assert await _version(engine) == set(starting)

        await _alembic("upgrade", "head")
        assert await _version(engine) == {head}
