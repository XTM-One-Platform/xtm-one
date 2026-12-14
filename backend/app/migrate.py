# SPDX-License-Identifier: Apache-2.0

"""Migrate the database schema and exit: ``python -m app.migrate``.

A deployment runs it as a one-shot step BEFORE any platform or worker pod is
replaced (a Helm ``pre-upgrade`` hook Job). It runs exactly what the platform
runs at startup (``run_migrations``: the migration advisory lock, Alembic
``upgrade head``, the column, extra and index reconciliation) with the same
retry on a transient database error, and nothing else: no HTTP server, no
seeding, no scheduler.

Exit 0 once the schema is at the image's head, 1 on any failure. A non-zero
exit fails the hook Job, so Helm aborts the upgrade and the release in place
(platform AND workers) keeps serving on the schema it was built for, instead
of new workers waiting forever for a platform that cannot start (#5311).

The platform keeps calling ``run_migrations`` in its own startup: behind this
step it finds nothing to apply, and a deployment without the step behaves as
before.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from app.core.config import settings
from app.core.logging import setup_logging
from app.core.utils import format_exception_message

logger = logging.getLogger("app.migrate")


async def migrate() -> None:
    """``run_migrations`` under the startup's transient-database retry, then close the pool."""
    from app.core.database import engine
    from app.core.db_availability import retry_while_database_unavailable
    from app.core.migrations import run_migrations

    try:
        await retry_while_database_unavailable("The database migrations", run_migrations)
    finally:
        await engine.dispose()


def main() -> int:
    setup_logging(debug=settings.debug, log_level=settings.log_level, log_format=settings.log_format)
    logger.info("Migrating the database schema before the rollout")
    try:
        asyncio.run(migrate())
    except Exception as exc:
        # ``_apply_pending_migrations`` already logged "Database migration FAILED"
        # with its traceback for an Alembic error; this line covers the rest
        # (an unrecognised revision, the database unreachable for good).
        logger.error(
            "Database migration FAILED before the rollout: %s; the rollout must stop here",
            format_exception_message(exc),
        )
        return 1
    logger.info("Database schema migrated; the rollout can replace the pods")
    return 0


if __name__ == "__main__":
    sys.exit(main())
