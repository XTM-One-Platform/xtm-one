# SPDX-License-Identifier: Apache-2.0
"""A ``not_relevant`` (scoping) close is accepted on a case with a validation plan (#4466).

A scoping verdict is not a fix claim: an agent closes ``resolved`` + ``not_relevant`` with evidence
on a case whose newest validation failed; the plan ends with a history note and the close cancels the
pending work. ``fixed`` / no kind and ``mitigated_watching`` still need a passing reference. The
vulnerability-policy apply (#4444) closes such cases the same way; OpenCTI's CVSS is read v4 > v3 > v2.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import close_cancel
from app.services.ctem.repairs import scope_gate_backfill as backfill
from app.services.ctem.scoping import same_upgrade

NOW = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
FAILED = [{"result": "failed", "provider": "opencti", "kind": "version_exposure"}]
EVIDENCE = "all members below cvss_min 7.0: CVE-2026-0001 v4 6.3, CVE-2026-0002 v4 6.9"


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    async def scalars(self, _query: Any) -> list[Any]:
        return []

    async def scalar(self, _query: Any) -> None:
        return None

    async def execute(self, _query: Any) -> Any:
        return SimpleNamespace(scalars=lambda: [], first=lambda: None, scalar_one_or_none=lambda: None)

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case() -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        state="waiting_decision",
        owner_user_id=None,
        due_at=None,
        validation_plan=True,
        validations=list(FAILED),
        resolution_kind=None,
        accepted_reason=None,
        accepted_until=None,
        state_since=None,
        trigger_path="code_flaw",
    )


@pytest.fixture
def closes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []

    async def _cancel(_db: Any, case: Any, **kw: Any) -> int:
        seen.append((case.id, kw["state"]))
        return 1

    async def _not_answered(_db: Any, _case_id: Any) -> bool:
        return False

    monkeypatch.setattr(close_cancel, "cancel_on_close", _cancel)
    monkeypatch.setattr(store, "close_without_retest_answered", _not_answered)
    return seen


async def _move(db: _Db, case: Any, **kw: Any) -> Any:
    return await store.update_case(cast(Any, db), case, actor="agent-1", actor_kind="agent", now=NOW, **kw)


async def test_an_agent_scoping_close_of_a_planned_case_is_accepted(closes: list[Any]) -> None:
    db, case = _Db(), _case()
    await _move(db, case, state="resolved", resolution_kind="not_relevant", evidence=EVIDENCE)
    assert (case.state, case.resolution_kind, case.validation_plan) == ("resolved", "not_relevant", False)
    notes = [e.reason for e in db.added if getattr(e, "kind", None) == "note"]
    assert notes and notes[0].startswith(rules.VALIDATION_PLAN_ENDED) and "cvss_min 7.0" in notes[0]
    assert closes == [(case.id, "resolved")]


async def test_a_scoping_close_still_needs_evidence(closes: list[Any]) -> None:
    with pytest.raises(rules.CaseRuleError, match="needs evidence"):
        await _move(_Db(), _case(), state="resolved", resolution_kind="not_relevant", evidence="")


@pytest.mark.parametrize("kind", [None, "fixed"])
async def test_a_fix_close_of_a_planned_case_still_needs_the_passing_reference(closes: list[Any], kind: Any) -> None:
    case = _case()
    with pytest.raises(rules.CaseRuleError, match="validation plan"):
        await _move(_Db(), case, state="resolved", resolution_kind=kind, evidence="ticket closed")
    assert case.state == "waiting_decision" and case.validation_plan is True and closes == []


async def test_mitigated_watching_without_a_passing_reference_is_still_refused(closes: list[Any]) -> None:
    with pytest.raises(rules.CaseRuleError):
        await _move(_Db(), _case(), state="mitigated_watching", evidence="waf rule")


def test_the_rule_is_pure() -> None:
    assert rules.ends_validation_plan(True, "resolved", same_upgrade.NOT_RELEVANT)
    assert not rules.ends_validation_plan(False, "resolved", same_upgrade.NOT_RELEVANT)
    assert not rules.ends_validation_plan(True, "resolved", "fixed")
    assert not rules.ends_validation_plan(True, "mitigated_watching", same_upgrade.NOT_RELEVANT)
    rules.check_transition(
        current="analyzing",
        target="resolved",
        actor_kind="agent",
        owner_user_id=None,
        evidence=EVIDENCE,
        now=NOW,
        validation_plan=True,
        validations=FAILED,
        resolution_kind=same_upgrade.NOT_RELEVANT,
    )


def test_the_opencti_fallback_reads_v4_then_v3_then_v2() -> None:
    nodes: list[dict[str, Any]] = [
        {"x_opencti_cvss_v4_base_score": 6.3, "x_opencti_cvss_base_score": 7.5, "x_opencti_cvss_v2_base_score": 9.3},
        {"x_opencti_cvss_v4_base_score": 6.9, "x_opencti_cvss_base_score": None},
    ]
    assert cve_reads.highest_scores(nodes)[0] == 6.9
    assert cve_reads.node_cvss({"x_opencti_cvss_v4_base_score": 0, "x_opencti_cvss_base_score": 5.0}) == 5.0
    assert cve_reads.node_cvss({"x_opencti_cvss_v2_base_score": "4.3"}) == 4.3
    assert cve_reads.node_cvss({}) is None
    assert cve_reads.highest_scores([{"x_opencti_cvss_v4_base_score": 7.1}])[0] == 7.1


def test_the_boot_pass_runs_again_for_this_rule() -> None:
    # #4442 bumped the version again (score_missing signals decided again first); the pass reruns.
    assert backfill.UPGRADE_REPAIR_VERSION not in ("4444", "4466")
    assert backfill.UPGRADE_MARKER_KEY.endswith(f":{backfill.UPGRADE_REPAIR_VERSION}")
