# SPDX-License-Identifier: Apache-2.0

"""#4207: a Dependabot ``fixed`` / ``auto_dismissed`` delivery reads the pinned version before closing."""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.integrations.providers.github import dependabot_close_guard as guard
from app.integrations.providers.gitlab.code_findings import GITLAB
from app.services.ctem.cases import case_audit as ctem_case_audit
from app.services.ctem.cases import (
    code_finding_events,
    member_close,
    signal_admission,
    signal_record,
    source_contradiction,
    source_events,
)
from app.services.ctem.cases import source_reopen as ctem_source_reopen
from app.services.ctem.scoping import pending_events
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import packages

ORG = uuid.uuid4()
SHA = "0123456789abcdef0123456789abcdef01234567"

UV_LOCK_OLD = """version = 1
[[package]]
name = "filelock"
version = "3.29.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "requests"
version = "2.32.3"
"""
UV_LOCK_NEW = UV_LOCK_OLD.replace('version = "3.29.0"', 'version = "4.2.1"')


def _alert(action: str, *, manifest: str = "shared/tools/connector_linter/uv.lock") -> dict[str, Any]:
    return {
        "action": action,
        "alert": {
            "number": 909,
            "dependency": {"package": {"ecosystem": "pip", "name": "filelock"}, "manifest_path": manifest},
            "security_advisory": {"ghsa_id": "GHSA-f", "severity": "medium"},
            "security_vulnerability": {
                "vulnerable_version_range": "< 4.2.1",
                "first_patched_version": {"identifier": "4.2.1"},
            },
        },
        "repository": {"id": 991, "full_name": "acme/connectors", "default_branch": "main"},
    }


def _fetch(text: str | None, *, fail: bool = False):
    async def _read(repository: str, branch: str, manifest: str) -> tuple[str, str | None]:
        assert (repository, branch) == ("acme/connectors", "main")
        if fail:
            raise guard.ReadFailedError("HTTP 502 on uv.lock")
        return SHA, text

    return _read


# ── The decision (pure) ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "text", "versions"),
    [
        ("uv.lock", UV_LOCK_OLD, ["3.29.0"]),
        ("poetry.lock", '[[package]]\nname = "FileLock"\nversion = "3.0.0"\n', ["3.0.0"]),
        ("requirements.txt", "requests==2.0\nfilelock==3.29.0 ; python_version > '3'\n", ["3.29.0"]),
        ("package-lock.json", '{"packages": {"": {}, "node_modules/filelock": {"version": "3.29.0"}}}', ["3.29.0"]),
        ("yarn.lock", 'filelock@^3.0.0, filelock@^3.1:\n  version "3.29.0"\n', ["3.29.0"]),
        ("go.sum", "github.com/acme/filelock v3.29.0/go.mod h1:x\n", []),
        ("Gemfile.lock", "    filelock (3.29.0)\n", ["3.29.0"]),
    ],
)
def test_the_pinned_version_is_read_from_the_common_manifests(path, text, versions) -> None:
    assert guard.pinned_versions(path, text, "filelock") == versions


def test_a_package_named_without_a_readable_version_is_still_there() -> None:
    assert guard.pinned_versions("setup.cfg", "install_requires =\n    filelock>=3\n", "filelock") == []
    assert guard.pinned_versions("setup.cfg", "install_requires =\n    filelockx>=3\n", "filelock") is None


@pytest.mark.parametrize(
    ("versions", "range_text", "patched", "expected"),
    [
        (["3.29.0"], "< 4.2.1", "4.2.1", True),
        (["4.2.1"], "< 4.2.1", "4.2.1", False),
        (["1.5.0"], ">= 1.0, < 2.0", "2.0", True),
        (["3.29.0"], "= 3.29.0", "", True),
        (["3.29.0"], "", "4.2.1", True),
        (["4.2.1", "3.0.0"], "< 4.2.1", "4.2.1", True),
        (["not-a-version"], "< 4.2.1", "4.2.1", None),
    ],
)
def test_still_vulnerable_reads_the_range_then_the_patched_version(versions, range_text, patched, expected) -> None:
    assert guard.still_vulnerable(versions, range_text, patched) is expected


# ── The five acceptance tests of the issue ────────────────────────────


@pytest.fixture
def wired(monkeypatch):
    """note_event wired to recorders: closes, contradictions, and the guard's fetch."""
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    seen: dict[str, list[Any]] = {"closed": [], "contradicted": []}

    async def _close(provider, external_id, *, note=None):
        seen["closed"].append((provider, external_id, note))
        return 1

    async def _contradict(provider, external_id, reason, facts):
        seen["contradicted"].append((provider, external_id, reason, dict(facts)))
        return 1

    monkeypatch.setattr(source_events, "close_at_source", _close)
    monkeypatch.setattr(source_events, "contradict_at_source", _contradict)

    def use(fetch):
        monkeypatch.setattr(guard, "_fetcher", lambda _integration_id: fetch)

    seen["use"] = use  # type: ignore[assignment]
    return seen


async def _deliver(action: str, **kw: Any) -> bool:
    return await source_events.note_event("github", f"dependabot_alert.{action}", _alert(action, **kw), verified=True)


async def test_fixed_while_the_manifest_still_pins_the_vulnerable_version_keeps_it_open(wired) -> None:
    wired["use"](_fetch(UV_LOCK_OLD))
    assert await _deliver("fixed") is False
    assert wired["closed"] == []
    [(provider, external_id, reason, facts)] = wired["contradicted"]
    assert (provider, external_id) == ("github", "991:909")
    assert facts["pinned"] == "3.29.0" and facts["patched"] == "4.2.1" and facts["sha"] == SHA
    assert "still pins filelock 3.29.0" in reason


async def test_fixed_with_the_patched_version_pinned_closes_with_the_version_and_sha(wired) -> None:
    wired["use"](_fetch(UV_LOCK_NEW))
    await _deliver("fixed")
    [(provider, external_id, note)] = wired["closed"]
    assert (provider, external_id) == ("github", "991:909")
    assert "filelock 4.2.1" in note and SHA[:12] in note
    assert wired["contradicted"] == []


async def test_fixed_with_the_manifest_gone_closes(wired) -> None:
    wired["use"](_fetch(None))
    await _deliver("fixed")
    assert len(wired["closed"]) == 1 and "no longer on the default branch" in wired["closed"][0][2]


async def test_a_person_dismissing_closes_as_today_without_a_read(wired) -> None:
    async def _never(*_a):
        raise AssertionError("a person's dismissal reads nothing")

    wired["use"](_never)
    await _deliver("dismissed")
    assert wired["closed"] == [("github", "991:909", None)]


async def test_a_failed_read_closes_nothing_and_warns(wired, caplog) -> None:
    wired["use"](_fetch(None, fail=True))
    with caplog.at_level(logging.WARNING, logger=guard.__name__):
        await _deliver("fixed")
        await _deliver("auto_dismissed")
    assert wired["closed"] == [] and wired["contradicted"] == []
    assert "left open" in caplog.text


async def test_auto_dismissed_is_checked_like_fixed(wired) -> None:
    wired["use"](_fetch(UV_LOCK_OLD))
    await _deliver("auto_dismissed")
    assert wired["closed"] == [] and len(wired["contradicted"]) == 1


async def test_a_delivery_without_a_manifest_is_unread_and_closes_nothing() -> None:
    verdict = await guard.check(_alert("fixed", manifest=""), None, fetch=_fetch(UV_LOCK_OLD))
    assert verdict.action == guard.UNREAD


# ── The case side ─────────────────────────────────────────────────────


class _Rows(list):
    def all(self):
        return list(self)


class _Session:
    """The reads of ``record_source_contradiction``: the signals, then per signal its open member and its last contradiction."""

    def __init__(self, signals: list, members: list) -> None:
        self.reads: list[Any] = [_Rows(signals), *members]
        self.added: list[Any] = []

    async def execute(self, _statement):
        value = self.reads.pop(0)
        if isinstance(value, _Rows):
            return SimpleNamespace(scalars=lambda: value)
        return SimpleNamespace(scalar_one_or_none=lambda: value, one_or_none=lambda: value)

    def add(self, obj: Any) -> None:
        self.added.append(obj)


def _last(reason: str, evidence: str = "{}") -> SimpleNamespace:
    return SimpleNamespace(reason=reason, evidence=evidence)


async def test_a_contradiction_writes_one_event_per_open_member_and_moves_nothing() -> None:
    case_id = uuid.uuid4()
    signal = SimpleNamespace(id=uuid.uuid4(), case_id=case_id)
    member = SimpleNamespace(open=True)
    db = _Session([signal], [member, None])
    written = await source_contradiction.record_source_contradiction(
        db, organization_id=ORG, provider="github", external_id="991:909", reason="still pinned", evidence={"a": 1}
    )
    assert written == 1 and member.open is True
    [event] = db.added
    assert event.kind == source_contradiction.SOURCE_CONTRADICTION == guard.CONTRADICTION_KIND
    assert event.case_id == case_id and event.issue == f"signal:{signal.id}" and '"a": 1' in event.evidence
    assert len(event.kind) <= 20
    assert ctem_case_audit.KIND_PHASE[event.kind] == "validation"


async def test_the_same_contradiction_seen_again_writes_no_second_event() -> None:
    signal = SimpleNamespace(id=uuid.uuid4(), case_id=uuid.uuid4())
    member = SimpleNamespace(open=True)
    db = _Session([signal], [member, _last("still pinned", '{"a": 1}')])
    written = await source_contradiction.record_source_contradiction(
        db, organization_id=ORG, provider="gitlab", external_id="77:42", reason="still pinned"
    )
    assert written == 0 and db.added == []


@pytest.mark.parametrize(("run", "written"), [("run-1", 0), ("run-2", 1)])
async def test_a_note_in_the_same_words_is_news_only_for_another_run(run: str, written: int) -> None:
    signal = SimpleNamespace(id=uuid.uuid4(), case_id=uuid.uuid4())
    db: Any = _Session([signal], [SimpleNamespace(open=True), _last("stopped on srv-1", '{"run": "run-1"}')])
    said = await source_contradiction.record_source_contradiction(
        db,
        organization_id=ORG,
        provider="attackiq",
        external_id="sim-1:1",
        reason="stopped on srv-1",
        evidence={"run": run},
        kind="note",
    )
    assert said == written == len(db.added)


async def test_a_changed_contradiction_writes_a_new_event() -> None:
    signal = SimpleNamespace(id=uuid.uuid4(), case_id=uuid.uuid4())
    member = SimpleNamespace(open=True)
    db = _Session([signal], [member, _last("still pinned 4.17.20")])
    written = await source_contradiction.record_source_contradiction(
        db, organization_id=ORG, provider="gitlab", external_id="77:42", reason="still pinned 4.17.21"
    )
    assert written == 1 and db.added[0].reason == "still pinned 4.17.21"


# ── GitLab: no longer listed but still pinned ─────────────────────────


def test_gitlab_still_pinned_reads_the_dependency_list() -> None:
    evidence = {"affected_package": "lodash", "installed_version": "4.17.20"}
    assert packages.still_listed(evidence, [{"product": "lodash", "version": "4.17.20"}]) == "4.17.20"
    assert packages.still_listed(evidence, [{"product": "lodash", "version": "4.17.21"}]) is None
    assert packages.still_listed(evidence, [{"product": "react", "version": "18.0.0"}]) is None


class _Db:
    def __init__(self) -> None:
        self.sync_session = object()

    @asynccontextmanager
    async def begin_nested(self):
        yield


async def test_a_gitlab_finding_gone_but_still_pinned_is_not_closed(monkeypatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    closed: list[str] = []
    contradicted: list[str] = []

    async def _record(_db, **_kw):
        return SimpleNamespace(id=uuid.uuid4()), False

    async def _gate(_db, _signal, *, created):
        return pending_events.PendingEvents()

    async def _stored(*_a) -> set[str]:
        return {"77:9001", "77:42"}

    async def _pinned(_db, _org, _provider, key, _rows):
        return ("still pinned", {"finding": key}) if key == "77:42" else None

    async def _close(_db, **kw):
        closed.append(kw["external_id"])
        return 1

    async def _contradict(_db, **kw):
        contradicted.append(kw["external_id"])
        return 1

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(ctem_code_findings, "_still_pinned", _pinned)
    monkeypatch.setattr(member_close, "close_signal_members", _close)
    monkeypatch.setattr(ctem_source_reopen, "reopen_listed", AsyncMock(return_value=0))
    monkeypatch.setattr(source_contradiction, "record_source_contradiction", _contradict)
    monkeypatch.setattr(code_finding_events, "publish_after_commit", lambda _db, _p: None)

    finding = {"external_id": "77:9001", "package": "react", "repository": "acme/web", "repository_id": "77"}
    software = {"77": [{"product": "lodash", "version": "4.17.20"}]}
    counts = await ctem_code_findings.record_findings(
        _Db(), {"77": [finding]}, organization_id=ORG, spec=GITLAB, software=software
    )
    assert contradicted == ["77:42"] and closed == [] and counts["closed"] == 0
    # Without the dependency list (Defender, or a caller that passes none), the close is unchanged.
    closed.clear()
    contradicted.clear()
    await ctem_code_findings.record_findings(_Db(), {"77": [finding]}, organization_id=ORG, spec=GITLAB)
    assert closed == ["77:42"] and contradicted == []
