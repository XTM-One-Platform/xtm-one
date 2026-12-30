# SPDX-License-Identifier: Apache-2.0

"""#4363: an alert GitHub reopens or reintroduces reopens the case member a source close closed.

``member_reopen.reopen_signal_members`` is the mirror of ``close_signal_members``:
the closed member of each signal recorded for the id opens again with one
``issue_reopened`` event; a case resolved by a source close (a passing provider
re-scan, written by the system) reopens and raises ``ctem_case.reopened``; a
person's close (accepted risk, a resolve by hand) keeps its state. The webhook
listener calls it for the reopening deliveries of Dependabot, code scanning and
secret scanning alerts, and the daily ``ctem_dependabot_gone`` pass reopens a
closed member whose alert the repository's open listing holds again.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.integrations.providers.github import deliveries as github
from app.integrations.providers.github import dependabot_gone as gone
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.cases import case_publish, case_topics, member_close, member_reopen, source_events
from app.services.ctem.core.check_results import RESCAN_KIND
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import signal_listeners as listeners
from tests.test_ctem_case_loop import CloseSession, FakeSession, _Rows, _signal

NOW = datetime(2026, 12, 8, 21, 0, tzinfo=UTC)
ORG = uuid.uuid4()
REPO = "acme/portal"


def _case(state: str = "new", **kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title="Upgrade glob in acme/portal",
        remediation_kind="upgrade",
        keys=["upgrade:acme/portal/glob@10.5.0"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
        validations=[],
        tickets=[],
    )
    base.update(kw)
    return CtemCase(**base)


class ReopenSession(FakeSession):
    """The reads of ``reopen_signal_members`` in order: the signals, then per signal its member
    and, on a resolved case, its newest state event."""

    def __init__(self, signals: list, reads: list, case: CtemCase):
        super().__init__()
        self.reads = [_Rows(signals), *reads]
        self.case = case

    async def execute(self, _statement: Any) -> Any:
        value = self.reads.pop(0) if self.reads else None
        if isinstance(value, _Rows):
            return SimpleNamespace(scalars=lambda: value)
        return SimpleNamespace(scalar_one_or_none=lambda: value)

    async def get(self, _model: object, _id: object, **_options: object) -> object:
        return self.case


def _member(case: CtemCase, signal: Any, *, open_: bool) -> CtemCaseIssue:
    return CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=open_)


def _state_event(actor: str) -> SimpleNamespace:
    return SimpleNamespace(to_value="resolved", actor=actor)


async def test_close_then_reintroduced_reopens_the_member_once() -> None:
    case = _case(state="analyzing")
    signal = _signal(case_id=case.id, trigger_path="code_flaw", state="case_opened")
    member = _member(case, signal, open_=True)
    other = _member(case, _signal(case_id=case.id), open_=True)
    closing = CloseSession([signal], [member], [(other.external_id,)], case)
    assert (
        await member_close.close_signal_members(closing, organization_id=ORG, provider="github", external_id="1:775")
        == 1
    )
    assert member.open is False and case.state == "analyzing"

    db = ReopenSession([signal], [member], case)
    events = pending_events.PendingEvents()
    reopened = await member_reopen.reopen_signal_members(
        db, organization_id=ORG, provider="github", external_id="1:775", events=events, now=NOW, note="reintroduced"
    )
    assert reopened == 1 and member.open is True and other.open is True
    rows = db.events("issue_reopened")
    assert [r.issue for r in rows] == [f"signal:{signal.id}"] and rows[0].reason == "reintroduced"
    assert case.state == "analyzing" and events.items == []


async def test_a_reopened_alert_reopens_a_case_its_source_close_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(member_reopen.case_asset_table, "names_of_signals", AsyncMock(return_value={"lap-a"}))
    case = _case(state="analyzing")
    signal = _signal(case_id=case.id, trigger_path="code_flaw", state="case_opened")
    member = _member(case, signal, open_=True)
    closing = CloseSession([signal], [member], [None], case)
    await member_close.close_signal_members(
        closing,
        organization_id=ORG,
        provider="github",
        external_id="1:775",
        events=pending_events.PendingEvents(),
        now=NOW,
    )
    assert case.state == "resolved" and case.validations[-1]["kind"] == RESCAN_KIND

    db = ReopenSession([signal], [member, _state_event(SYSTEM_ACTOR)], case)
    events = pending_events.PendingEvents()
    assert (
        await member_reopen.reopen_signal_members(
            db, organization_id=ORG, provider="github", external_id="1:775", events=events, now=NOW
        )
        == 1
    )
    assert member.open is True and case.state == "new" and case.resolution_kind is None
    assert [name for name, _, _ in events.items] == [case_topics.CASE_REOPENED]
    assert db.events("state")[-1].to_value == "new"
    # #7343: the source's own close proves nothing any more of the device it reports again.
    assert case.validations[-1]["before_reopening"] == {"at": NOW.isoformat(), "devices": ["lap-a"]}


async def test_a_reopened_alert_whose_member_is_open_writes_nothing() -> None:
    case = _case(state="analyzing")
    signal = _signal(case_id=case.id, trigger_path="code_flaw", state="case_opened")
    db = ReopenSession([signal], [_member(case, signal, open_=True)], case)
    events = pending_events.PendingEvents()
    assert (
        await member_reopen.reopen_signal_members(
            db, organization_id=ORG, provider="github", external_id="1:775", events=events
        )
        == 0
    )
    assert db.added == [] and events.items == []
    assert await member_reopen.reopen_signal_members(db, organization_id=ORG, provider="github", external_id="") == 0


async def test_a_persons_close_is_never_undone() -> None:
    case = _case(state="accepted_risk", accepted_reason="compensating control")
    signal = _signal(case_id=case.id, trigger_path="code_flaw", state="case_opened")
    member = _member(case, signal, open_=False)
    db = ReopenSession([signal], [member], case)
    events = pending_events.PendingEvents()
    assert (
        await member_reopen.reopen_signal_members(
            db, organization_id=ORG, provider="github", external_id="1:775", events=events
        )
        == 1
    )
    # The member counts under open_at_source_count; the decision stands.
    assert member.open is True and case.state == "accepted_risk" and case.accepted_reason == "compensating control"
    assert events.items == [] and db.events("state") == []


async def test_a_resolve_by_a_person_after_the_rescan_is_never_undone() -> None:
    case = _case(state="resolved", validations=[{"kind": RESCAN_KIND, "result": "passed", "provider": "github"}])
    signal = _signal(case_id=case.id, trigger_path="code_flaw", state="case_opened")
    member = _member(case, signal, open_=False)
    db = ReopenSession([signal], [member, _state_event("user-1")], case)
    assert (
        await member_reopen.reopen_signal_members(db, organization_id=ORG, provider="github", external_id="1:775") == 1
    )
    assert member.open is True and case.state == "resolved"


async def test_a_case_resolved_by_a_proving_check_is_never_undone() -> None:
    case = _case(state="resolved", validations=[{"kind": "validation", "result": "passed", "provider": "openaev"}])
    signal = _signal(case_id=case.id, trigger_path="code_flaw", state="case_opened")
    member = _member(case, signal, open_=False)
    db = ReopenSession([signal], [member], case)
    assert (
        await member_reopen.reopen_signal_members(db, organization_id=ORG, provider="github", external_id="1:775") == 1
    )
    assert case.state == "resolved"


# ── the listener ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "event_key,payload,external_id",
    [
        (
            "dependabot_alert.reintroduced",
            {"alert": {"number": 775}, "repository": {"id": 1, "full_name": REPO}},
            "1:775",
        ),
        (
            "code_scanning_alert.reopened",
            {"alert": {"number": 9, "rule": {"id": "py/sql"}}, "repository": {"id": 1, "full_name": REPO}},
            None,
        ),
    ],
)
async def test_the_listener_reopens_before_the_re_sighting(
    monkeypatch: pytest.MonkeyPatch, event_key: str, payload: dict, external_id: str | None
) -> None:
    asked: list[tuple[str, str, str]] = []

    async def _reopen(provider: str, external_id: str, *, note: Any = None, session_factory: Any = None) -> int:
        asked.append((provider, external_id, note))
        return 1

    def _no_match(*_a: Any) -> None:
        return None

    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    monkeypatch.setattr(source_events, "_reopen_at_source", _reopen)
    monkeypatch.setattr(listeners, "match", _no_match)
    await source_events.note_event("github", event_key, payload, verified=True)
    expected = external_id or github.scanning_alert_id(payload)
    assert expected and asked == [("github", expected, f"reopened at source: {event_key} {expected}")]
    asked.clear()
    await source_events.note_event("github", event_key, payload, verified=True, replay=True)
    assert asked == []  # a resync replay never reopens


async def test_reopen_at_source_commits_and_publishes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class _Db:
        async def commit(self) -> None:
            calls.append("commit")

    @asynccontextmanager
    async def _session() -> Any:
        yield _Db()

    async def _primary(_db: Any) -> SimpleNamespace:
        return SimpleNamespace(id=ORG)

    async def _reopen(
        _db: Any,
        *,
        organization_id: Any,
        provider: str,
        external_id: str,
        events: Any,
        note: Any,
        source_closed_only: bool,
    ) -> int:
        assert source_closed_only is False  # a delivery reopens every closed member, as before (#6858)
        calls.append(f"reopen {provider} {external_id}")
        return 1

    async def _publish(_pending: Any) -> None:
        calls.append("publish")

    monkeypatch.setattr("app.services.organizations.get_primary", _primary)
    monkeypatch.setattr(member_reopen, "reopen_signal_members", _reopen)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    assert await source_events._reopen_at_source("github", "1:775", session_factory=_session) == 1
    assert calls == ["reopen github 1:775", "commit", "publish"]
    assert await source_events._reopen_at_source("github", "", session_factory=_session) == 0


# ── the daily pass ─────────────────────────────────────────────────────────


def _gone_member(number: str) -> gone.Member:
    return gone.Member(external_id=f"1:{number}", repository=REPO, number=number, ghsa_id="GHSA-x", package="glob")


def test_to_reopen_reads_the_open_listing_only() -> None:
    listing = gone.Listing(ok=True, open_alerts=[{"number": 775}])
    out = gone.to_reopen([_gone_member("775"), _gone_member("776")], listing)
    assert [c.external_id for c in out] == ["1:775"]
    assert out[0].reason == f"alert open again at GitHub: {REPO} alert 775"
    assert gone.to_reopen([_gone_member("775")], gone.Listing(ok=False)) == []


async def test_the_daily_pass_reopens_a_closed_member_whose_alert_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _open(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {}

    async def _closed(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        # 775 is open again at GitHub; 776 was fixed and stays closed.
        return {REPO: [_gone_member("775"), _gone_member("776")]}

    async def _publish(_pending: Any) -> None:
        return None

    reopened: list[tuple[str, str]] = []

    async def _reopen(
        _db: Any, *, organization_id: Any, provider: str, external_id: str, events: Any, note: str
    ) -> int:
        reopened.append((external_id, note))
        return 1

    async def _get(path: str) -> tuple[int, Any]:
        return (200, [{"number": 775}]) if "state=open" in path else (404, None)

    class _Db:
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(gone, "open_members", _open)
    monkeypatch.setattr(gone, "closed_members", _closed)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    counts = await gone.run_pass(_Db(), ORG, _get, reopen=_reopen)  # type: ignore[arg-type]
    assert reopened == [("1:775", f"alert open again at GitHub: {REPO} alert 775")]
    assert counts["reopened"] == 1 and counts["closed"] == 0 and counts["errors"] == 0


async def test_the_daily_pass_reopens_nothing_when_the_listing_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _open(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {}

    async def _closed(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {REPO: [_gone_member("775")]}

    async def _publish(_pending: Any) -> None:
        return None

    async def _reopen(*_a: Any, **_k: Any) -> int:
        raise AssertionError("nothing reopens on an unread listing")

    async def _get(_path: str) -> tuple[int, Any]:
        return 500, None

    class _Db:
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(gone, "open_members", _open)
    monkeypatch.setattr(gone, "closed_members", _closed)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    counts = await gone.run_pass(_Db(), ORG, _get, reopen=_reopen)  # type: ignore[arg-type]
    assert counts["reopened"] == 0 and counts["errors"] == 1
