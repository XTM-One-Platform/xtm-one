"""The daily Dependabot pass checks a stale "fixed" alert against its manifest, and a source close never takes a decision (#4493).

A ``fixed`` or ``auto_dismissed`` alert read by number in the daily pass closed its
member directly, without the #4207 manifest guard the webhook path applies; the
last member closing then resolved a case waiting on a person's remediation
decision and cancelled that decision. Now:

* the pass routes ``fixed`` and ``auto_dismissed`` through the guard: a still
  vulnerable pin records a ``source_contradiction`` and keeps the member open,
  a patched pin closes with the guard's note, an unread manifest closes nothing;
  a person's ``dismissed`` closes as before;
* ``close_signal_members`` stores the rescan inconclusive, with a note, when the
  case's remediation decision is open or its running versions still read an
  asset below the fixed version; the case keeps its state and its work.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.github import dependabot_close_guard as close_guard
from app.integrations.providers.github import dependabot_gone as gone
from app.models.ctem_case import CtemCaseIssue
from app.services import ctem_case_versions as case_versions
from app.services.ctem.cases import case_publish, close_cancel, close_hold, member_close, open_gates
from app.services.ctem.core.check_results import RESCAN_KIND
from tests.test_ctem_case_loop import NOW, ORG, CloseSession, _case, _signal

REPO = "FiligranHQ/example"
LISTING = "state=open&per_page=100"
ALERT = {
    "number": 7,
    "state": "fixed",
    "fixed_at": "2026-12-02T18:51:09Z",
    "dependency": {"package": {"name": "glob", "ecosystem": "npm"}, "manifest_path": "package-lock.json"},
    "security_vulnerability": {"vulnerable_version_range": "< 9.0.0", "first_patched_version": {"identifier": "9.0.0"}},
}


def _member(number: str = "7") -> gone.Member:
    return gone.Member(external_id=f"123:{number}", repository=REPO, number=number, ghsa_id="GHSA-x", package="glob")


def _get(alert: dict[str, Any]) -> gone.Get:
    async def get(path: str) -> tuple[int, Any]:
        if path.endswith(LISTING):
            return 200, []
        if path.endswith("/alerts/7"):
            return 200, alert
        return 500, None

    return get


class _Db:
    async def commit(self) -> None:
        return None


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    found: dict[str, list[Any]] = {"closed": [], "contradicted": [], "guarded": []}

    async def members(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {REPO: [_member()]}

    async def none(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {}

    async def publish(_pending: Any) -> None:
        return None

    monkeypatch.setattr(gone, "open_members", members)
    monkeypatch.setattr(gone, "closed_members", none)
    monkeypatch.setattr(case_publish, "publish_pending", publish)
    return found


def _close(found: dict[str, list[Any]]) -> Any:
    async def close(_db: Any, *, external_id: str, note: str, **_kw: Any) -> int:
        found["closed"].append((external_id, note))
        return 1

    return close


def _contradict(found: dict[str, list[Any]]) -> Any:
    async def contradict(_db: Any, *, external_id: str, reason: str, evidence: Any, **_kw: Any) -> int:
        found["contradicted"].append((external_id, reason, dict(evidence)))
        return 1

    return contradict


def _guard(found: dict[str, list[Any]], verdict: close_guard.Verdict) -> Any:
    async def guard(payload: Any) -> close_guard.Verdict:
        found["guarded"].append(payload)
        return verdict

    return guard


@pytest.mark.asyncio
async def test_a_fixed_alert_whose_lockfile_still_pins_the_vulnerable_version_stays_open(recorded: Any) -> None:
    verdict = close_guard.Verdict(
        close_guard.CONTRADICTION, "GitHub says fixed but package-lock.json still pins glob 8.1.0", {"pinned": "8.1.0"}
    )
    counts = await gone.run_pass(
        _Db(),  # type: ignore[arg-type]
        ORG,
        _get(ALERT),
        close=_close(recorded),
        guard=_guard(recorded, verdict),
        contradict=_contradict(recorded),
    )
    assert recorded["closed"] == []
    assert recorded["contradicted"] == [("123:7", verdict.note, {"pinned": "8.1.0"})]
    assert counts["contradicted"] == 1 and counts["closed"] == 0 and counts["errors"] == 0
    payload = recorded["guarded"][0]
    assert payload["repository"]["full_name"] == REPO and payload["alert"]["number"] == 7


@pytest.mark.asyncio
async def test_a_fixed_alert_whose_lockfile_pins_a_patched_version_closes_with_the_guard_note(recorded: Any) -> None:
    verdict = close_guard.Verdict(
        close_guard.CLOSE, "closed at source: glob 9.0.0 in package-lock.json at abc (patched 9.0.0)"
    )
    counts = await gone.run_pass(
        _Db(),  # type: ignore[arg-type]
        ORG,
        _get(ALERT),
        close=_close(recorded),
        guard=_guard(recorded, verdict),
        contradict=_contradict(recorded),
    )
    assert recorded["contradicted"] == []
    [(external_id, note)] = recorded["closed"]
    assert external_id == "123:7" and note.startswith("alert fixed at GitHub on 2026-12-02T18:51:09Z")
    assert verdict.note in note
    assert counts["closed_at_source"] == 1


@pytest.mark.asyncio
async def test_an_unread_manifest_closes_nothing_and_counts_an_error(recorded: Any) -> None:
    counts = await gone.run_pass(
        _Db(),  # type: ignore[arg-type]
        ORG,
        _get(ALERT),
        close=_close(recorded),
        guard=_guard(recorded, close_guard.Verdict(close_guard.UNREAD, "HTTP 502")),
        contradict=_contradict(recorded),
    )
    assert recorded["closed"] == [] and recorded["contradicted"] == []
    assert counts["errors"] == 1


@pytest.mark.asyncio
async def test_a_person_dismissal_closes_without_the_guard(recorded: Any) -> None:
    dismissed = {"number": 7, "state": "dismissed", "dismissed_at": "2026-12-02T18:51:09Z"}
    await gone.run_pass(
        _Db(),  # type: ignore[arg-type]
        ORG,
        _get(dismissed),
        close=_close(recorded),
        guard=_guard(recorded, close_guard.Verdict(close_guard.CONTRADICTION, "never read")),
        contradict=_contradict(recorded),
    )
    assert recorded["guarded"] == []
    assert recorded["closed"] == [("123:7", f"alert dismissed at GitHub on 2026-12-02T18:51:09Z: {REPO} alert 7")]


def test_guarded_payload_reads_only_the_rule_states() -> None:
    assert gone.guarded_payload(REPO, ALERT) == {
        "alert": ALERT,
        "repository": {"full_name": REPO, "default_branch": ""},
    }
    assert gone.guarded_payload(REPO, {**ALERT, "state": "auto_dismissed"}) is not None
    assert gone.guarded_payload(REPO, {**ALERT, "state": "dismissed"}) is None
    assert gone.guarded_payload(REPO, None) is None


def test_the_rest_alert_body_feeds_the_guard_facts() -> None:
    facts = close_guard._alert_facts(gone.guarded_payload(REPO, ALERT) or {})
    assert facts["repository"] == REPO and facts["manifest"] == "package-lock.json"
    assert facts["package"] == "glob" and facts["patched"] == "9.0.0" and facts["vulnerable_range"] == "< 9.0.0"


def _closing(case: Any) -> tuple[CloseSession, CtemCaseIssue]:
    signal = _signal(case_id=case.id, trigger_path="code_flaw", state="case_opened")
    member = CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True)
    return CloseSession([signal], [member], [None], case), member


@pytest.mark.asyncio
async def test_a_source_close_never_resolves_a_case_whose_decision_waits_on_a_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _case(trigger_path="code_flaw", remediation_kind="upgrade", state="waiting_decision")

    async def keys(_db: Any, case_id: str) -> set[str]:
        return {f"ctem:remediation:{case_id}"}

    async def no_cancel(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("an open decision is never cancelled by a source close")

    monkeypatch.setattr(open_gates, "open_gate_item_keys", keys)
    monkeypatch.setattr(close_cancel, "cancel_on_close", no_cancel)
    db, member = _closing(case)
    closed = await member_close.close_signal_members(
        db,  # type: ignore[arg-type]
        organization_id=ORG,
        provider="github",
        external_id="123:7",
        note="alert fixed at GitHub",
        now=NOW,
    )
    assert closed == 1 and member.open is False
    assert case.state == "waiting_decision"
    entry = case.validations[-1]
    assert entry["kind"] == RESCAN_KIND and entry["result"] == "inconclusive" and entry["conclusive"] is False
    [note] = db.events("note")
    assert (note.reason or "").startswith(close_hold.CLOSE_PROPOSED)


@pytest.mark.asyncio
async def test_a_source_close_with_assets_still_below_fixed_keeps_the_case(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(trigger_path="code_flaw", remediation_kind="upgrade", state="analyzing")

    async def no_keys(_db: Any, _case_id: str) -> set[str]:
        return set()

    async def below(_db: Any, _case: Any, **_kw: Any) -> dict[str, Any]:
        return {"assets_below_fixed": 1, "assets_on_fixed": 0}

    monkeypatch.setattr(open_gates, "open_gate_item_keys", no_keys)
    monkeypatch.setattr(case_versions, "for_case", below)
    db, _member_row = _closing(case)
    await member_close.close_signal_members(
        db,  # type: ignore[arg-type]
        organization_id=ORG,
        provider="github",
        external_id="123:7",
        now=NOW,
    )
    assert case.state == "analyzing"
    assert case.validations[-1]["result"] == "inconclusive"
    assert "1 asset(s) below the fixed version" in (db.events("note")[0].reason or "")


@pytest.mark.asyncio
async def test_a_source_close_with_every_asset_fixed_resolves_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(trigger_path="code_flaw", remediation_kind="upgrade", state="analyzing")

    async def no_keys(_db: Any, _case_id: str) -> set[str]:
        return set()

    async def fixed(_db: Any, _case: Any, **_kw: Any) -> dict[str, Any]:
        return {"assets_below_fixed": 0, "assets_on_fixed": 1}

    monkeypatch.setattr(open_gates, "open_gate_item_keys", no_keys)
    monkeypatch.setattr(case_versions, "for_case", fixed)
    db, _member_row = _closing(case)
    await member_close.close_signal_members(
        db,  # type: ignore[arg-type]
        organization_id=ORG,
        provider="github",
        external_id="123:7",
        now=NOW,
    )
    assert case.state == "resolved" and case.resolution_kind == "fixed"
    assert db.events("note") == []


@pytest.mark.asyncio
async def test_a_hold_read_that_fails_keeps_the_earlier_close(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(trigger_path="code_flaw", remediation_kind="upgrade", state="analyzing")

    async def broken(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(open_gates, "open_gate_item_keys", broken)
    monkeypatch.setattr(case_versions, "for_case", broken)
    assert await close_hold.source_close_hold(CloseSession([], [], [], case), case) is None  # type: ignore[arg-type]
