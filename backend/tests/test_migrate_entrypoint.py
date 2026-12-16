"""``python -m app.migrate``: the pre-upgrade migration step (#5554).

A Helm pre-upgrade hook Job runs it before any pod is replaced; its exit code
is what aborts a rollout on a failed migration (#5311), so the contract under
test is the exit code and the log line the alerts read.
"""

from __future__ import annotations

import ast
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from app import migrate as migrate_module


class _Engine:
    def __init__(self) -> None:
        self.disposed = 0

    async def dispose(self) -> None:
        self.disposed += 1


def _patch(monkeypatch: pytest.MonkeyPatch, run: Callable[[], Awaitable[None]]) -> _Engine:
    import app.core.database as database
    import app.core.migrations as migrations

    engine = _Engine()
    monkeypatch.setattr(migrations, "run_migrations", run)
    monkeypatch.setattr(database, "engine", engine)
    # The job's own logging setup replaces the handlers pytest captures with.
    monkeypatch.setattr(migrate_module, "setup_logging", lambda **kwargs: None)
    return engine


def test_success_exits_zero_and_disposes_the_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def run() -> None:
        calls.append("run")

    engine = _patch(monkeypatch, run)

    assert migrate_module.main() == 0
    assert calls == ["run"]
    assert engine.disposed == 1


def test_a_failed_migration_exits_one_and_logs_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> None:
        raise RuntimeError("Alembic migration failed")

    engine = _patch(monkeypatch, run)

    with caplog.at_level(logging.ERROR, logger="app.migrate"):
        assert migrate_module.main() == 1
    assert "Database migration FAILED before the rollout" in caplog.text
    assert engine.disposed == 1


def test_a_transient_database_error_is_retried_like_the_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.core.db_availability as db_availability

    seen: list[object] = []

    async def run() -> None:
        seen.append(1)

    async def retry(step: str, run: Callable[[], Awaitable[None]], **kwargs: Any) -> None:
        seen.append(step)
        await run()

    monkeypatch.setattr(db_availability, "retry_while_database_unavailable", retry)
    _patch(monkeypatch, run)

    assert migrate_module.main() == 0
    assert seen == ["The database migrations", 1]


def test_the_entrypoint_imports_no_web_app() -> None:
    """The job must not start the FastAPI app (its import runs the platform's startup wiring)."""
    tree = ast.parse(Path(migrate_module.__file__).read_text())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module} | {
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
    }
    assert not {"app.main", "app.worker"} & imported
