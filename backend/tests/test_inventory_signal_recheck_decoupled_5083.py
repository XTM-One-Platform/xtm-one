"""#5083: the inventory sync row reflects the inventory only; fork signals are discarded from the repository."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import sync as osync
from app.services.inventory.connectors import code


class _Savepoint:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: Any) -> bool:
        return False


class _Db:
    info: dict[str, Any]

    def __init__(self) -> None:
        self.info = {}

    async def flush(self) -> None:
        return None

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()


def test_the_left_out_kind_is_read_from_the_repository() -> None:
    assert code.left_out_kind({"fork": True}, {}) == "fork"
    assert code.left_out_kind({"archived": True}, {}) == "archived"
    assert code.left_out_kind({"fork": True}, {"include_forks": "true"}) == ""
    assert code.left_out_kind({"fork": False, "archived": False}, {}) == ""


def _facts(evidence: dict[str, Any]) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="software",
        subject_ref="lodash",
        source_provider="github",
        evidence=evidence,
    )


@pytest.mark.asyncio
async def test_a_fork_signal_without_a_payload_flag_is_flagged_from_the_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    async def left_out(_db: Any, _source: str) -> dict[str, str]:
        return {"acme/chronicle-content-hub": "fork"}

    async def kinds(_db: Any, _source: str) -> tuple[str, ...]:
        return ("archived", "fork")

    monkeypatch.setattr(store, "left_out_repositories", left_out)
    monkeypatch.setattr(store, "repositories_left_out", kinds)
    facts = await store._with_repository_scope(
        cast(AsyncSession, _Db()), _facts({"repository": "Acme/Chronicle-Content-Hub"})
    )
    assert facts.evidence[gate.REPOSITORY_FORK] is True
    assert gate.repository_not_imported(facts) == "fork"
    # A repository the sync imports is untouched.
    other = await store._with_repository_scope(cast(AsyncSession, _Db()), _facts({"repository": "acme/opencti"}))
    assert gate.REPOSITORY_FORK not in other.evidence and gate.repository_not_imported(other) == ""


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return self._rows


class _SelectDb(_Db):
    def __init__(self, rows: list[Any]) -> None:
        super().__init__()
        self.rows = rows

    async def execute(self, _stmt: Any) -> _Rows:
        rows, self.rows = self.rows, []
        return _Rows(rows)


@pytest.mark.asyncio
async def test_the_waiting_fork_signals_are_discarded_without_a_payload_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    async def kinds(_db: Any, _source: str) -> tuple[str, ...]:
        return ("archived", "fork")

    monkeypatch.setattr(store, "repositories_left_out", kinds)
    rows = [
        SimpleNamespace(
            evidence={"repository": "acme/chronicle-content-hub"},
            decision={"reason_code": "subject_unresolved", "inputs": {"a": 1}},
            state="to_validate",
            updated_at=None,
            gate_attempted_at=None,
        )
        for _ in range(3)
    ]
    at = datetime(2026, 12, 11, tzinfo=UTC)
    count = await store.discard_left_out_repositories(
        cast(AsyncSession, _SelectDb(list(rows))),
        organization_id=uuid.uuid4(),
        source="github",
        left_out={"acme/chronicle-content-hub": "fork"},
        now=at,
    )
    assert count == 3
    for row in rows:
        assert row.state == "discarded"
        assert row.decision["reason_code"] == store.REPOSITORY_NOT_IMPORTED_CODE
        assert row.decision["reason_params"] == {"reason": "fork"}
        assert row.decision["inputs"] == {"a": 1}
        assert row.gate_attempted_at == at
    # A kind an enabled sync imports is not discarded.
    assert (
        await store.discard_left_out_repositories(
            cast(AsyncSession, _SelectDb([])),
            organization_id=uuid.uuid4(),
            source="github",
            left_out={"acme/x": "mirror"},
        )
        == 0
    )


def _sync() -> Any:
    return SimpleNamespace(section="assets", source="github")


@pytest.mark.asyncio
async def test_the_inventory_result_carries_no_recheck_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    """A capped and failing recheck stays on the signal side: no warning, no recheck_truncated on the run."""
    tracked: list[tuple[str, dict[str, Any]]] = []

    async def track(name: str, settings: dict[str, Any], work: Any) -> Any:
        outcome = await work
        tracked.append((name, outcome))
        return outcome

    async def unmatched(_db: Any, _source: str, **_kw: Any) -> dict[str, Any]:
        return {"to_validate": 5000, "truncated": True, "remaining": 45}

    async def held(_db: Any, **_kw: Any) -> dict[str, Any]:
        return {"error": "statement timeout"}

    async def discard(_db: Any, _source: str, left_out: dict[str, str]) -> dict[str, Any]:
        return {"discarded": 5045}

    monkeypatch.setattr(ctem_pass_runs, "track", track)
    monkeypatch.setattr(osync, "_recheck_source_unmatched", unmatched)
    monkeypatch.setattr(osync, "_recheck_held_signals", held)
    monkeypatch.setattr(osync, "_discard_left_out", discard)
    plan = SimpleNamespace(error=None, left_out={"acme/chronicle-content-hub": "fork"})
    result: dict[str, Any] = {"added": 1, "updated": 116, "removed": 0, "error": None, "rows_written": 117}
    await osync._signal_recheck(cast(AsyncSession, _Db()), _sync(), plan, result, {}, held=True, source=True)
    assert "warning" not in result and "recheck_truncated" not in result and "recheck_remaining" not in result
    assert result["source_recheck_pending"] is True
    # #6607: a failed held recheck is owed even when no earlier run owed it.
    assert result["held_recheck_pending"] is True
    signal = result["signal_recheck"]
    assert signal["left_out_discarded"] == 5045
    assert signal["stopped"] is True and signal["remaining"] == 45
    assert "statement timeout" in signal["error"]
    assert tracked and tracked[0][0] == osync.SIGNAL_RECHECK_NAME
    assert osync.SIGNAL_RECHECK_NAME in ctem_pass_runs.PASS_NAMES
    # The inventory counters are the inventory's own.
    assert (result["added"], result["updated"], result["removed"], result["error"]) == (1, 116, 0, None)
