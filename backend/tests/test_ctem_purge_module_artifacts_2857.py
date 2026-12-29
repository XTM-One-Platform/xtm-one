# SPDX-License-Identifier: Apache-2.0

"""#2857: a signal purge may remove the module artifacts its purged cases created; the job closes its steps."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import package_reads
from app.services.ctem.cases import case_artifacts as artifacts
from app.services.ctem.cases import intake_pause
from app.services.ctem.core import redis_connection
from app.services.ctem.scheduling import signal_purge as purge

ADMIN = uuid.UUID("00000000-0000-4000-8000-000000000001")
T0 = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
DRAFT = "11111111-2222-3333-4444-555555555555"


def _event(kind: str, at: datetime, **kw: Any) -> Any:
    return SimpleNamespace(
        kind=kind,
        at=at,
        to_value=kw.get("to"),
        from_value=kw.get("from_"),
        reason=kw.get("reason"),
        evidence=kw.get("evidence"),
    )


def _history(*, drafted: bool = False) -> list[Any]:
    page = f"https://cti.example/dashboard/data/import/draft/{DRAFT}" if drafted else "https://cti.example/g/1"
    return [
        _event("created", T0, reason="signal 1"),
        _event("threat_package", T0 + timedelta(minutes=1), to="grp-1", from_="cov-1", reason="CTEM c", evidence=page),
        _event("scenario", T0 + timedelta(minutes=2), to="sc-1"),
        _event("scenario", T0 + timedelta(minutes=3), to="sc-1"),
    ]


# ── what a case created ─────────────────────────────────────────────────


def test_a_case_lists_its_grouping_coverage_and_scenario_once() -> None:
    found = artifacts.artifacts_of("c1", _history(), T0)
    assert [(a["module"], a["type"], a["id"]) for a in found] == [
        ("opencti", "grouping", "grp-1"),
        ("opencti", "security_coverage", "cov-1"),
        ("openaev", "scenario", "sc-1"),
    ]
    assert found[0]["touched_at"] == (T0 + timedelta(minutes=3)).isoformat()
    assert found[0]["case_created_at"] == T0.isoformat()
    assert artifacts.count_by_module(found) == {"opencti": 2, "openaev": 1}


def test_a_drafted_package_lists_its_draft_first() -> None:
    found = artifacts.artifacts_of("c1", _history(drafted=True), T0)
    assert (found[0]["type"], found[0]["id"]) == ("draft", DRAFT)
    assert found[1]["draft"] == DRAFT


def test_a_case_without_artifacts_lists_nothing() -> None:
    assert artifacts.artifacts_of("c1", [_event("created", T0, reason="signal 1")]) == []


@pytest.mark.parametrize(
    ("created", "updated", "kept"),
    [
        (T0 + timedelta(minutes=1), T0 + timedelta(minutes=5), None),
        (T0 + timedelta(minutes=1), T0 + timedelta(hours=2), "kept: changed after the case"),
        (T0 - timedelta(days=3), T0 + timedelta(minutes=5), "kept: created before the case"),
        (None, T0, "kept: its creation time could not be read"),
        (T0 + timedelta(minutes=1), "garbage", "kept: its last change could not be read"),
    ],
)
def test_only_an_object_the_case_created_and_nobody_changed_goes(created: Any, updated: Any, kept: str | None) -> None:
    art = artifacts.artifacts_of("c1", _history(), T0)[0]

    def stamp(value: Any) -> Any:
        return value.isoformat() if isinstance(value, datetime) else value

    why = artifacts._verdict(stamp(created), stamp(updated), art)
    if kept is None:
        assert why is None
    else:
        assert why is not None and why.startswith(kept)


def test_a_naive_module_stamp_reads_as_utc() -> None:
    assert artifacts.edited_after("2026-11-28T10:05:00", T0.isoformat()) is False


# ── the removal ─────────────────────────────────────────────────────────


class _Modules:
    """OpenCTI GraphQL and OpenAEV REST as the removal calls them."""

    def __init__(self, *, recurring: bool = False, draft_status: str = "open") -> None:
        self.edited: set[str] = set()
        self.recurring, self.draft_status = recurring, draft_status
        self.deleted: list[str] = []

    def stamps(self, oid: str) -> tuple[str, str]:
        updated = T0 + (timedelta(hours=5) if oid in self.edited else timedelta(minutes=4))
        return (T0 + timedelta(minutes=1)).isoformat(), updated.isoformat()

    async def opencti(self, _cred: Any, query: str, variables: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        oid = variables["id"]
        if query.startswith("mutation"):
            self.deleted.append(oid)
            return {}, None
        if "draftWorkspace" in query:
            return {"draftWorkspace": {"id": oid, "draft_status": self.draft_status}}, None
        created, updated = self.stamps(oid)
        root = "grouping" if "grouping(" in query else "securityCoverage"
        return {root: {"id": oid, "created_at": created, "updated_at": updated}}, None

    async def openaev(self, _base: str, _headers: Any, method: str, path: str, _action: str, **_kw: Any) -> Any:
        oid = path.rsplit("/", 1)[-1]
        if method == "delete":
            self.deleted.append(oid)
            return SimpleNamespace(content=b"", json=dict), None
        created, updated = self.stamps(oid)
        body = {"scenario_id": oid, "scenario_created_at": created, "scenario_updated_at": updated}
        if self.recurring:
            body["scenario_recurrence"] = "0 0 * * *"
        return SimpleNamespace(content=b"{}", json=lambda: body), None


@pytest.fixture
def modules(monkeypatch: pytest.MonkeyPatch) -> _Modules:
    fake = _Modules()
    monkeypatch.setattr(package_reads, "live_query", fake.opencti)
    monkeypatch.setattr("app.integrations.providers.openaev._common._api", fake.openaev)
    return fake


CREDS: dict[str, tuple[str, dict[str, str]] | None] = {"opencti": ("https://cti", {}), "openaev": ("https://aev", {})}


async def test_remove_deletes_the_grouping_coverage_and_scenario(modules: _Modules) -> None:
    out = await artifacts.remove_artifacts(CREDS, artifacts.artifacts_of("c1", _history(), T0))
    assert modules.deleted == ["grp-1", "cov-1", "sc-1"]
    assert {o["action"] for o in out} == {"removed"}
    assert artifacts.tally(out)["artifacts_removed"] == {"opencti": 2, "openaev": 1}


async def test_the_coverage_retired_by_the_case_delete_is_still_removed(modules: _Modules) -> None:
    # delete_cases -> retire_coverage writes the coverage at purge time, hours after the case.
    modules.edited = {"cov-1"}
    out = await artifacts.remove_artifacts(CREDS, artifacts.artifacts_of("c1", _history(), T0))
    assert modules.deleted == ["grp-1", "cov-1", "sc-1"]
    assert {o["action"] for o in out} == {"removed"}


async def test_an_edited_artifact_is_kept_and_named(modules: _Modules) -> None:
    modules.edited = {"grp-1"}
    out = await artifacts.remove_artifacts(CREDS, artifacts.artifacts_of("c1", _history(), T0))
    assert "grp-1" not in modules.deleted and "sc-1" in modules.deleted
    kept = next(o for o in out if o["id"] == "grp-1")
    assert kept["action"].startswith("kept: changed after the case")
    assert artifacts.tally(out)["artifacts_kept"] == {"opencti": 1, "openaev": 0}


async def test_a_recurring_scenario_is_never_deleted(modules: _Modules) -> None:
    modules.recurring = True
    out = await artifacts.remove_artifacts(CREDS, artifacts.artifacts_of("c1", _history(), T0))
    assert "sc-1" not in modules.deleted
    assert [o["action"] for o in out if o["id"] == "sc-1"] == ["kept: recurring scenario"]


async def test_a_drafted_package_goes_with_its_draft(modules: _Modules) -> None:
    out = await artifacts.remove_artifacts(CREDS, artifacts.artifacts_of("c1", _history(drafted=True), T0))
    # The draft is deleted once; what lived only in it is gone with it.
    assert modules.deleted == [DRAFT, "sc-1"]
    assert {o["action"] for o in out} == {"removed"}


async def test_a_validated_draft_is_kept(modules: _Modules) -> None:
    modules.draft_status = "validated"
    out = await artifacts.remove_artifacts(CREDS, artifacts.artifacts_of("c1", _history(drafted=True), T0))
    assert DRAFT not in modules.deleted
    assert [o["action"] for o in out if o["id"] == DRAFT] == ["kept: draft is validated"]


async def test_no_module_access_keeps_everything(modules: _Modules) -> None:
    out = await artifacts.remove_artifacts({"opencti": None}, artifacts.artifacts_of("c1", _history(), T0))
    assert modules.deleted == []
    assert all(o["action"].startswith("kept: no ") for o in out)


# ── the job ─────────────────────────────────────────────────────────────


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def exists(self, key: str) -> int:
        return int(key in self.data)

    async def delete(self, key: str) -> int:
        return int(self.data.pop(key, None) is not None)


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def commit(self) -> None:
        return None


def _sessions() -> _Session:
    return _Session()


@pytest.fixture
def job(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    seen: dict[str, Any] = {"removed": None}

    async def _cases(sessions: Any, actor_id: Any, *, progress: Any, collect: Any = None, **_kw: Any) -> int:
        seen["collect"] = collect
        if collect is not None:
            collect.extend(artifacts.artifacts_of("c1", _history(), T0))
        return 1

    async def _signals(sessions: Any, *, progress: Any) -> int:
        return 2

    async def _raised(db: Any) -> dict[str, int]:
        return {}

    async def _remove(sessions: Any, actor_id: Any, found: list[dict[str, Any]]) -> dict[str, Any]:
        seen["removed"] = found
        return artifacts.tally([{**a, "action": "removed"} for a in found])

    async def _nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    monkeypatch.setattr(redis_connection, "connect", _client)
    monkeypatch.setitem(intake_pause.LOCAL, "paused", False)
    monkeypatch.setitem(intake_pause.LOCAL, "status", None)
    monkeypatch.setattr(purge, "purge_cases", _cases)
    monkeypatch.setattr(purge, "purge_signals", _signals)
    monkeypatch.setattr(purge, "clear_raised_state", _raised)
    monkeypatch.setattr(purge, "remove_module_artifacts", _remove)
    monkeypatch.setattr(purge, "_audit", _nothing)
    monkeypatch.setattr(purge, "_announce", _nothing)
    monkeypatch.setattr(purge, "_replay_refused", _nothing)
    monkeypatch.setattr(purge, "_hold_recompute", _nothing)

    async def _snapshot(_sessions: Any) -> dict[str, int]:
        return {"kept": 0, "not_kept": 0}

    monkeypatch.setattr(purge, "snapshot_manual", _snapshot)

    async def _no_hand_made_cases(_sessions: Any) -> dict[str, Any]:
        return {"manual_cases_kept": 0, "manual_case_signals_kept": 0, "kept_case_ids": []}

    monkeypatch.setattr(purge, "keep_manual_cases", _no_hand_made_cases)
    monkeypatch.setattr(purge, "_replay_manual", _nothing)
    return seen


async def test_the_default_purge_touches_no_module(job: dict[str, Any]) -> None:
    status = purge.new_status("k", SimpleNamespace(id=ADMIN), resync=False)
    assert status["module_artifacts"] == "keep"
    done = await purge.run_job(status, ADMIN, sessions=_sessions)
    assert done["state"] == "done" and job["collect"] is None and job["removed"] is None
    assert "artifacts_removed" not in done["steps"]["purge"]["counts"]


async def test_remove_reports_per_module_on_the_purge_step(job: dict[str, Any]) -> None:
    status = purge.new_status("r", SimpleNamespace(id=ADMIN), resync=False, module_artifacts="remove")
    done = await purge.run_job(status, ADMIN, sessions=_sessions)
    assert done["state"] == "done", done["error"]
    counts = done["steps"]["purge"]["counts"]
    assert counts["artifacts_removed"] == {"opencti": 2, "openaev": 1}
    assert counts["cases"] == 1 and len(counts["artifacts"]) == 3


async def test_a_step_cut_under_the_job_closes_with_it(job: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """The record read done while its resync step still read running with 0 of N routes."""

    async def _cut(**_kw: Any) -> dict[str, Any]:
        raise asyncio.CancelledError

    async def _held(_sessions: Any) -> int:
        return 0

    monkeypatch.setattr("app.services.ctem.scheduling.signal_resync.reraise_held", _held)

    status = purge.new_status("c", SimpleNamespace(id=ADMIN), resync=True)
    with pytest.raises(asyncio.CancelledError):
        await purge.run_job(status, ADMIN, sessions=_sessions, resync=_cut)
    assert status["steps"]["resync"]["state"] == "failed"
    # #2996: a cancellation is named as the platform restart it is, with the routes it did not reach.
    assert status["state"] == "failed"
    assert status["error"].startswith("resync: stopped by a platform restart before its end; routes not reached: ")
    assert all(step["state"] != "running" for step in status["steps"].values())
