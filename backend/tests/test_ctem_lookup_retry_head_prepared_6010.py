# SPDX-License-Identifier: Apache-2.0

"""#6010 third reopen: on a build whose worker runs #6038 the lookup retry still prepared one row a run.

The bulk CVE read answered and the bulk threat and fix prefetch read a head of 5-7 rows (``rows_bulk``), but the two
took 9-12 s of the read window one after the other; the per-row loop of ``prepare_cve_reads`` then read row 0 whatever
the clock and returned at index 1 on its deadline check, so the head rows whose reads already sat in the cache were
deferred (``rows_bulk 5-7``, ``rows_prepared 1``). Now the head rows are prepared until ``HEAD_PREPARE_GRACE_SECONDS``
past the window (inside the decision reserve), and only the rows behind the head keep the window.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.scoping import scope_gate_store as store
from tests.test_ctem_lookup_retry_select_bound_6010 import _Db, _decided, _row, _run
from tests.test_ctem_lookup_retry_slow_reads_6010 import _slow_opencti


def _head_prefetch_to_the_window(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The production shape: the head's concurrent reads answer just after the read window has ended."""
    taken = _slow_opencti(monkeypatch)

    async def _reads(_db: Any, _reader: Any, reads: dict[Any, Any], **_kw: Any) -> dict[Any, Any]:
        taken["row_reads"] += len(reads)
        await asyncio.sleep((ctem_cve_software.read_timeout() or 0.0) + 0.1)
        return {key: ["software"] for key in reads}

    monkeypatch.setattr(ctem_cve_software, "reads_with_access", _reads)
    return taken


async def test_head_rows_read_by_the_bulk_prefetch_are_all_prepared_and_decided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The head prefetch ends past the read window, so the window closes after row 0
    # (before: rows_bulk 7, rows_prepared 1, rows_decided 1, the head deferred).
    rows = [_row(n) for n in range(500)]
    db = _Db(rows, select_seconds=1.0)
    taken = _head_prefetch_to_the_window(monkeypatch)

    counts, phases, spent = await _run(db, 20.0)
    decided = _decided(counts)
    print(  # noqa: T201 - the figures quoted in the PR body
        f"#6010 third reopen lookup_retry (head read to the window, 20 s): decided={decided} "
        f"rows_bulk={phases.get('rows_bulk')} head_prepared={phases.get('head_prepared')} "
        f"rows_prepared={phases.get('rows_prepared')} rows_decided={phases.get('rows_decided')} "
        f"one_by_one={taken['one_by_one']} run={spent:.2f}s"
    )
    assert phases["rows_bulk"] >= 5
    # Every head row the bulk prefetch read is prepared, though the window ended after row 0.
    assert phases["head_prepared"] >= 5
    assert phases["rows_prepared"] >= phases["head_prepared"]
    assert decided >= 5 and phases["rows_decided"] == decided
    # The head answered from the cache: no head row read OpenCTI one by one.
    assert taken["one_by_one"] == 0
    assert spent < 25.0


async def test_rows_behind_the_head_still_stop_at_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    # The grace covers the head alone: the row after it is never read past the window.
    rows = [_row(n) for n in range(30)]
    db = _Db(rows)
    _head_prefetch_to_the_window(monkeypatch)
    monkeypatch.setattr(store, "prefetch_row_bound", lambda count, _deadline, **_kw: min(count, 3))
    prepared = await store.prepare_cve_reads(
        db,  # type: ignore[arg-type]
        rows[:25],
        profiles={"org": object()},  # type: ignore[dict-item]
        links={"org": None},  # type: ignore[dict-item]
        deadline=time.monotonic() + 1.0,
        states=("to_validate",),
        stats={},
        row_seconds=store.LOOKUP_RETRY_ROW_SECONDS,
    )
    assert prepared == 3
