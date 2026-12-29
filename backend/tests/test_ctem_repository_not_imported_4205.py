"""GitHub signals of fork or archived repositories the asset sync never imports (#4205).

The GitHub assets sync leaves forks and archived repositories out by default
(``organization_context_code.keep_repository``), but the repository listeners recorded
every alert, so a fork's Dependabot alerts waited ``to_validate`` / ``subject_unresolved``
forever. The listeners now flag the repository kind in the evidence and the gate discards
such a signal ``repository_not_imported`` while every GitHub assets sync leaves that kind out.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.github import deliveries as github
from app.services.ctem.repairs import repository_scope_repair as repair
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signal_listeners as listeners
from app.services.inventory.connectors.code import keep_repository, left_out_kinds
from app.services.organization import profile as oc

FORK = "acme/left-pad-fork"
TODAY = date(2026, 12, 8)


def _alert(**repository: Any) -> dict[str, Any]:
    return {
        "action": "created",
        "alert": {
            "number": 3,
            "dependency": {"package": {"ecosystem": "npm", "name": "left-pad"}, "manifest_path": "package.json"},
            "security_advisory": {"ghsa_id": "GHSA-xxxx", "cve_id": "CVE-2026-1"},
            "security_vulnerability": {"severity": "high", "vulnerable_version_range": "< 2"},
        },
        "repository": {"id": 77, "full_name": FORK, **repository},
    }


def _evidence(payload: dict[str, Any]) -> dict[str, Any]:
    found = listeners.match("github", "dependabot_alert.created", payload)
    assert found is not None
    evidence: dict[str, Any] = found[1]["evidence"]
    return evidence


def _profile(*assets: str) -> oc.OrganizationProfile:
    return oc.parse_profile({"assets_exposure": [{"name": name, "criticality": "high"} for name in assets]})


def _facts(evidence: dict[str, Any], left_out: tuple[str, ...]) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="software",
        subject_ref="left-pad",
        source_provider="github",
        evidence=evidence,
        repositories_left_out=left_out,
    )


def test_the_dependabot_listener_flags_a_fork_and_an_archived_repository() -> None:
    assert _evidence(_alert(fork=True))[gate.REPOSITORY_FORK] is True
    assert _evidence(_alert(archived=True))[gate.REPOSITORY_ARCHIVED] is True
    plain = _evidence(_alert(fork=False, archived=False))
    assert gate.REPOSITORY_FORK not in plain and gate.REPOSITORY_ARCHIVED not in plain


def test_the_other_repository_listeners_flag_a_fork() -> None:
    repository = {"id": 77, "full_name": FORK, "fork": True}
    assert github.repository_scope(repository) == {gate.REPOSITORY_FORK: True}
    secret = github.secret_scanning_signal(
        {"alert": {"number": 1, "secret_type": "github_pat"}, "repository": repository}
    )
    code = github.code_scanning_signal({"alert": {"number": 2, "rule": {"id": "py/sql"}}, "repository": repository})
    for signal in (secret, code):
        assert signal is not None
        assert signal["evidence"][gate.REPOSITORY_FORK] is True


def test_the_sync_filters_and_the_kinds_left_out_agree() -> None:
    assert left_out_kinds({}) == ("fork", "archived")
    assert left_out_kinds({"include_forks": "true"}) == ("archived",)
    assert left_out_kinds({"include_forks": ["true"], "include_archived": True}) == ()
    assert not keep_repository({}, {"fork": True}, {})
    assert keep_repository({}, {"fork": True}, {"include_forks": "true"})


def test_a_fork_with_include_forks_off_is_discarded_repository_not_imported() -> None:
    decision = gate.decide(_profile(), _facts(_evidence(_alert(fork=True)), ("fork", "archived")), today=TODAY)
    assert decision.record["state"] == "discarded"
    assert decision.record["reason_code"] == "repository_not_imported"
    assert decision.record["reason_params"] == {"reason": "fork"}


def test_an_archived_repository_is_discarded_with_its_reason() -> None:
    decision = gate.decide(_profile(), _facts(_evidence(_alert(archived=True)), ("fork", "archived")), today=TODAY)
    assert decision.record["reason_code"] == "repository_not_imported"
    assert decision.record["reason_params"] == {"reason": "archived"}


def test_a_fork_with_include_forks_on_resolves_to_the_imported_asset() -> None:
    decision = gate.decide(_profile(FORK), _facts(_evidence(_alert(fork=True)), ("archived",)), today=TODAY)
    assert decision.record["reason_code"] not in ("repository_not_imported", "subject_unresolved")


def test_a_fork_with_include_forks_on_not_imported_yet_still_waits() -> None:
    decision = gate.decide(_profile(), _facts(_evidence(_alert(fork=True)), ("archived",)), today=TODAY)
    assert decision.record["reason_code"] == "subject_unresolved"


def test_a_non_fork_repository_not_imported_is_unchanged() -> None:
    decision = gate.decide(_profile(), _facts(_evidence(_alert(fork=False)), ("fork", "archived")), today=TODAY)
    assert decision.record["state"] == "to_validate"
    assert decision.record["reason_code"] == "subject_unresolved"


def test_another_source_with_the_flag_is_never_discarded_by_it() -> None:
    facts = _facts({gate.REPOSITORY_FORK: True}, ("fork", "archived"))
    other = replace(facts, source_provider="manual")
    assert gate.repository_not_imported(other) == ""


class _Scalars:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def scalars(self) -> list[Any]:
        return self._values


class _Db:
    def __init__(self, filters: list[dict[str, Any]]) -> None:
        self.filters = filters
        self.info: dict[str, Any] = {}

    async def execute(self, _query: Any) -> _Scalars:
        return _Scalars(self.filters)


@pytest.mark.asyncio
async def test_the_kinds_left_out_are_those_every_enabled_github_sync_leaves_out() -> None:
    assert await store.repositories_left_out(cast(AsyncSession, _Db([])), "github") == ("archived", "fork")
    both = cast(AsyncSession, _Db([{}, {"include_forks": "true"}]))
    assert await store.repositories_left_out(both, "github") == ("archived",)


def _row(repository: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        evidence={"repository": repository, "assets": [repository]},
        state="to_validate",
    )


@pytest.mark.asyncio
async def test_the_repair_dry_run_counts_and_the_real_run_flags_and_decides_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_row(FORK), _row(FORK), _row("acme/app")]
    decided: list[list[Any]] = []

    async def waiting(_db: Any, _org: Any) -> list[Any]:
        return rows

    async def left_out(_db: Any, _source: str) -> tuple[str, ...]:
        return ("archived", "fork")

    async def again(_db: Any, batch: list[Any], **_kw: Any) -> dict[str, int]:
        decided.append(batch)
        return {"discarded": len(batch)}

    async def read(name: str) -> dict[str, Any] | None:
        return {"fork": name == FORK, "archived": False}

    class _Flush:
        async def flush(self) -> None:
            return None

    monkeypatch.setattr(repair, "waiting_signals", waiting)
    monkeypatch.setattr(store, "repositories_left_out", left_out)
    monkeypatch.setattr(store, "_decide_again", again)

    db = cast(AsyncSession, _Flush())
    dry = await repair.repair_repository_scope(db, uuid.uuid4(), read, dry_run=True)
    assert dry["waiting"] == 3 and dry["repositories"] == 2 and dry["read"] == 2
    assert dry["flagged"] == {"fork": 2} and dry["would_discard"] == 2
    assert "decided" not in dry and not decided
    assert all(gate.REPOSITORY_FORK not in r.evidence for r in rows)

    real = await repair.repair_repository_scope(db, uuid.uuid4(), read, dry_run=False)
    assert real["decided"] == {"discarded": 2}
    assert [r.evidence.get(gate.REPOSITORY_FORK) for r in rows] == [True, True, None]
    assert decided == [rows[:2]]


@pytest.mark.asyncio
async def test_the_repair_counts_a_repository_github_did_not_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def waiting(_db: Any, _org: Any) -> list[Any]:
        return [_row(FORK)]

    async def left_out(_db: Any, _source: str) -> tuple[str, ...]:
        return ("fork",)

    async def read(_name: str) -> dict[str, Any] | None:
        return None

    monkeypatch.setattr(repair, "waiting_signals", waiting)
    monkeypatch.setattr(store, "repositories_left_out", left_out)
    result = await repair.repair_repository_scope(cast(AsyncSession, object()), uuid.uuid4(), read, dry_run=True)
    assert result["unread"] == [FORK] and result["would_discard"] == 0


class _SelectDb:
    """Records the signal select of :func:`store.recheck_source_unmatched` and answers no row."""

    def __init__(self) -> None:
        self.seen: list[Any] = []

    async def execute(self, statement: Any) -> _Scalars:
        self.seen.append(statement)
        return _Scalars([])


async def _recheck_sql(monkeypatch: pytest.MonkeyPatch, source: str, left_out: tuple[str, ...]) -> str:
    from datetime import UTC, datetime

    from sqlalchemy.dialects import postgresql

    async def kinds(_db: Any, _source: str) -> tuple[str, ...]:
        return left_out

    monkeypatch.setattr(store, "repositories_left_out", kinds)
    db = _SelectDb()
    counts = await store.recheck_source_unmatched(
        cast(AsyncSession, db), organization_id=uuid.uuid4(), source=source, since=datetime(2026, 12, 8, tzinfo=UTC)
    )
    assert counts == {}
    return str(db.seen[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]


@pytest.mark.asyncio
async def test_turning_include_forks_on_makes_the_github_sync_decide_the_discarded_forks_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sql = await _recheck_sql(monkeypatch, "github", ("archived",))
    assert "repository_not_imported" in sql and "discarded" in sql
    assert "'fork'" in sql and "'archived'" not in sql
    assert "subject_unresolved" in sql


@pytest.mark.asyncio
async def test_a_kind_every_sync_leaves_out_is_never_decided_again(monkeypatch: pytest.MonkeyPatch) -> None:
    sql = await _recheck_sql(monkeypatch, "github", ("archived", "fork"))
    assert "repository_not_imported" not in sql and "subject_unresolved" in sql


@pytest.mark.asyncio
async def test_another_source_recheck_never_reads_the_discarded_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    sql = await _recheck_sql(monkeypatch, "openaev", ())
    assert "repository_not_imported" not in sql


def test_a_discarded_fork_decided_again_with_include_forks_on_waits_or_resolves() -> None:
    evidence = _evidence(_alert(fork=True))
    assert gate.decide(_profile(), _facts(evidence, ("archived",)), today=TODAY).record["state"] == "to_validate"
    resolved = gate.decide(_profile(FORK), _facts(evidence, ("archived",)), today=TODAY).record
    assert resolved["state"] != "discarded"
