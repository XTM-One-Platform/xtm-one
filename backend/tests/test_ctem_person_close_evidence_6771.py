# SPDX-License-Identifier: Apache-2.0
"""#6771: an agent does not reopen a case a person closed or accepted when nothing new was written since.

* A signal counts once it joined the case, not when the case only held it.
* A validation counts when it failed: pending, inconclusive and passing results say nothing against the close.
* An agent's own write that proves nothing (a pending check, a mapped CVE) never lifts the person's decision.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_publish
from app.services.ctem.cases import case_write_guard as guard
from app.services.ctem.scoping import case_history, case_relevance, pending_events
from app.services.ctem.signals.case_link import SIGNAL_HELD, SIGNAL_HELD_ACCEPTED, SIGNAL_HELD_CLOSED
from tests.test_ctem_case_tools import NOW, env  # noqa: F401  (fixture)

CLOSED = ["resolved", "accepted_risk"]
PERSON = "11111111-1111-4111-8111-111111111111"
CASE_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")


def _row(kind: str, *, minutes: int, actor: str = "system", case_id: uuid.UUID = CASE_ID, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case_id, actor=actor, kind=kind, at=NOW + timedelta(minutes=minutes), **kw)


def _close(state: str, case_id: uuid.UUID = CASE_ID) -> CtemCaseEvent:
    return _row("state", minutes=-30, actor=PERSON, case_id=case_id, from_value="new", to_value=state)


def _refusal(state: str, *since: CtemCaseEvent, validations: list[dict[str, Any]] | None = None) -> str | None:
    return guard.person_close_refusal(state, "analyzing", [_close(state), *since], {PERSON}, validations)


@pytest.mark.parametrize("state", CLOSED)
@pytest.mark.parametrize("held", SIGNAL_HELD)
def test_a_held_signal_is_no_new_evidence(state: str, held: str) -> None:
    sighting = _row("signal", minutes=-25, to_value=held)
    refusal = _refusal(state, sighting)
    assert refusal is not None
    assert "a signal that joined the case" in refusal and "a failed validation" in refusal
    # A later signal that joined the case is.
    assert _refusal(state, sighting, _row("signal", minutes=-20)) is None


@pytest.mark.parametrize("state", CLOSED)
@pytest.mark.parametrize("result", ["pending", "error", "inconclusive", "passed", "not_exposed"])
def test_a_validation_that_does_not_contradict_the_close_is_no_new_evidence(state: str, result: str) -> None:
    assert _refusal(state, _row("validation", minutes=-25, to_value=result, evidence="openaev:sim-1")) is not None


@pytest.mark.parametrize("state", CLOSED)
def test_a_failed_validation_is_new_evidence_unless_it_is_not_conclusive(state: str) -> None:
    failed = _row("validation", minutes=-25, to_value="failed", evidence="openaev:sim-1")
    entry = {"provider": "openaev", "ref": "sim-1", "result": "failed"}
    assert _refusal(state, failed, validations=[entry]) is None
    assert _refusal(state, failed, validations=[{**entry, "conclusive": True}]) is None
    assert _refusal(state, failed, validations=[{**entry, "conclusive": False}]) is not None
    # Another check's entry says nothing about this one.
    assert _refusal(state, failed, validations=[{**entry, "ref": "sim-0", "conclusive": False}]) is None


@pytest.mark.parametrize("state", CLOSED)
@pytest.mark.parametrize("kind", ["issue_added", "issue_reopened"])
def test_an_issue_added_or_reopened_by_its_source_is_new_evidence(state: str, kind: str) -> None:
    assert _refusal(state, _row(kind, minutes=-25, issue="opencti:vuln--2")) is None


def _closed_case(env: Any, monkeypatch: pytest.MonkeyPatch, state: str, *since: CtemCaseEvent) -> None:  # noqa: F811
    env.case.state = state
    env.case.owner_user_id = env.user_id
    if state == "accepted_risk":
        env.case.accepted_reason = "accepted until the next maintenance window"
        env.case.accepted_until = NOW + timedelta(days=30)
    history = [_close(state, env.case.id), *since]

    async def _events(_db: object, case_ids: list[object]) -> dict[object, list[object]]:
        added = [r for r in env.db.added if isinstance(r, CtemCaseEvent)]
        return {cid: [*history, *added] for cid in case_ids}

    async def _people(_db: object, _history: object) -> set[str]:
        return {PERSON}

    async def _publish(_pending: pending_events.PendingEvents) -> None:
        return None

    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(guard, "people_among", _people)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)


async def _reopen(env: SimpleNamespace) -> str:  # noqa: F811
    return str(
        await env.call("update_ctem_case", case_id=str(env.case.id), state="analyzing", reason="the finding is back")
    )


@pytest.mark.parametrize("state", CLOSED)
async def test_the_tool_refuses_a_reopen_after_a_held_signal(
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    held = SIGNAL_HELD_ACCEPTED if state == "accepted_risk" else SIGNAL_HELD_CLOSED
    _closed_case(env, monkeypatch, state, _row("signal", minutes=-25, case_id=env.case.id, to_value=held))
    answer = await _reopen(env)
    assert answer.startswith("Refused:") and "a person closed this case" in answer, answer
    assert env.case.state == state and env.db.commits == 0


@pytest.mark.parametrize("state", CLOSED)
@pytest.mark.parametrize("check", [{"result": "pending"}, {"result": "not_exposed", "conclusive": False}])
async def test_an_agents_own_check_that_proves_nothing_does_not_lift_the_close(
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    check: dict[str, Any],
) -> None:
    _closed_case(env, monkeypatch, state)
    await env.call(
        "record_ctem_case_validation", case_id=str(env.case.id), provider="openaev", ref="simulation-42", **check
    )
    assert [r.kind for r in env.db.added if isinstance(r, CtemCaseEvent)] == ["validation"]
    answer = await _reopen(env)
    assert answer.startswith("Refused:") and "a person closed this case" in answer, answer
    assert env.case.state == state


async def test_an_agents_undated_passive_read_does_not_lift_an_acceptance(
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The platform stores such a read ``failed`` and not conclusive (#4303); a conclusive failure counts."""
    _closed_case(env, monkeypatch, "accepted_risk")
    check = {"case_id": str(env.case.id), "provider": "openaev", "result": "failed", "evidence_type": "exposure"}
    await env.call("record_ctem_case_validation", **check, ref="read-1", source_mode="passive")
    assert env.case.validations[-1]["conclusive"] is False
    assert (await _reopen(env)).startswith("Refused:")

    await env.call("record_ctem_case_validation", **check, ref="scan-1", source_mode="active", conclusive=True)
    answer = await _reopen(env)
    assert not answer.startswith("Refused:"), answer
    assert env.case.state == "analyzing"


@pytest.mark.parametrize("state", CLOSED)
async def test_a_cve_an_agent_maps_adds_no_issue_and_does_not_lift_the_close(
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    _closed_case(env, monkeypatch, state)
    mapped = {"cve": "CVE-2026-0002", "basis": "the advisory names it", "source": "the vendor's advisory page"}
    answer = await env.call("update_ctem_case", case_id=str(env.case.id), cves=[mapped])
    kinds = {r.kind for r in env.db.added if isinstance(r, CtemCaseEvent)}
    assert case_relevance.CVE_RECORD_KIND in kinds and not kinds & guard.NEW_EVIDENCE_KINDS, answer
    assert (await _reopen(env)).startswith("Refused:")
