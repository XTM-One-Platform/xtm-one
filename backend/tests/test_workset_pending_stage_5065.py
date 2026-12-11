"""What a pending workset item waits on, and how a stall reads (#5065)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.services.workset import SPENT_BUDGET_LEAD
from app.services.workset_processing import retry_due_at
from app.services.workset_read import Progress, _DocumentState, pending_stage

_NOW = datetime(2026, 12, 11, 18, 0, tzinfo=UTC)


def _workset(processing: str = "auto") -> SimpleNamespace:
    return SimpleNamespace(
        processing=processing, implicit=False, auto_calls_used=0, max_auto_calls=200, auto_calls_window_started_at=None
    )


def _item(**values) -> SimpleNamespace:
    base = {
        "status": "pending",
        "claimed_at": None,
        "attempt_count": 0,
        "error_message": None,
        "updated_at": _NOW,
    }
    base.update(values)
    return SimpleNamespace(**base)


def test_a_document_still_embedding_is_named_with_its_status() -> None:
    stage = pending_stage(_workset(), _item(), _DocumentState("processing"), now=_NOW)
    assert stage == "document embedding (document processing)"


def test_an_embedded_item_waits_for_the_summary_pass() -> None:
    assert pending_stage(_workset(), _item(), _DocumentState("ready"), now=_NOW) == "summary pass queued"


def test_a_transient_retry_names_the_attempt_the_time_and_the_error() -> None:
    item = _item(attempt_count=1, error_message="429 rate limited", updated_at=_NOW)
    stage = pending_stage(_workset(), item, _DocumentState("ready"), now=_NOW)
    assert (
        stage == "transient retry scheduled (attempt 1, next at 2026-12-11T18:00+00:00, last error: 429 rate limited)"
    )
    assert retry_due_at(item) == _NOW + timedelta(seconds=30)


def test_a_budget_deferral_is_named_apart() -> None:
    item = _item(error_message=f"{SPENT_BUDGET_LEAD} (200/200 calls).")
    stage = pending_stage(_workset(), item, _DocumentState("ready"), now=_NOW)
    assert stage is not None and stage.startswith("deferred on the summarisation budget")


def test_an_item_that_is_not_pending_has_no_stage() -> None:
    assert pending_stage(_workset(), _item(status="ready"), None, now=_NOW) is None


def test_a_stall_names_its_stage_and_drops_the_no_estimate_line() -> None:
    progress = Progress(
        added=2, pending=1, ready=1, stalled=True, waiting_seconds=900, waiting_on="summary pass queued"
    )
    described = progress.describe()
    assert (
        "STALLED: an outstanding item has made no progress for 15 minute(s) (stage: summary pass queued)" in described
    )
    assert "No estimate yet" not in described


def test_a_pending_item_that_is_not_stalled_says_what_it_waits_on() -> None:
    progress = Progress(added=1, pending=1, waiting_on="document embedding (document pending)")
    described = progress.describe()
    assert "STALLED" not in described
    assert "Outstanding work: document embedding (document pending)." in described
