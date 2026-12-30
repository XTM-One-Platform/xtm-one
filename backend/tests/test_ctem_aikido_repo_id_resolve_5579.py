# SPDX-License-Identifier: Apache-2.0
"""#5579: an Aikido repository named by Aikido's own id alone is resolved to its repository name.

A live Aikido webhook names an issue's repository by ``code_repo_id`` only, Aikido's numeric id, which
no inventory row is keyed on: every signal parked ``subject_unresolved`` and nothing said so. The
listener now reads the repository detail with the integration's credential, writes ``owner/name`` to
``evidence.assets``, names an id it could not resolve, and a health check reports a source whose
signals mostly resolve to nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any

import pytest

from app.integrations.providers.aikido import repo_names as names
from app.integrations.providers.aikido import signal_resync as aikido_resync
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signal_listeners as listeners
from app.services.organization import profile as oc

TODAY = date(2026, 12, 15)
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    names.clear_cache()


def _delivery(**body: Any) -> dict[str, Any]:
    return {
        "event_type": "issue.open.created",
        "payload": {"id": 1418672846, "type": "open_source", "affected_package": "lodash", **body},
    }


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": "Product source code", "criticality": "critical", "asset_names": ["Org/repo"]}],
            "assets_exposure": [{"name": "Org/repo", "source": "github", "external_id": "123456789"}],
        }
    )


def _facts(fields: Mapping[str, Any]) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="code_flaw",
        lens="inside",
        subject_kind="code",
        subject_ref=str(fields["ref"]),
        source_provider="aikido",
        source_external_id=str(fields["external_id"]),
        evidence=dict(fields["evidence"]),
    )


class _Reader:
    """A repository detail double: the answers by path, and the paths it was asked."""

    def __init__(self, answers: dict[str, Mapping[str, Any] | None]) -> None:
        self.answers = answers
        self.asked: list[tuple[str, str]] = []

    async def __call__(self, integration_id: str, path: str) -> Mapping[str, Any] | None:
        self.asked.append((integration_id, path))
        return self.answers.get(path)


async def _signal(payload: dict[str, Any], reader: _Reader, integration_id: str = "int-1") -> dict[str, Any]:
    matched = listeners.match("aikido", "issue_open_created", payload)
    assert matched is not None
    fields = matched[1]
    await names.enrich(fields, payload, integration_id, read=reader)
    return fields


async def test_a_repository_named_by_its_id_alone_resolves_to_its_inventory_row() -> None:
    reader = _Reader({"/repositories/code/4242": {"id": 4242, "name": "repo", "url": "https://github.com/Org/repo"}})
    fields = await _signal(_delivery(code_repo_id=4242), reader)
    assert fields["evidence"]["assets"] == ["Org/repo", "4242"]
    assert fields["evidence"]["code_repo_name"] == "Org/repo"
    assert names.UNRESOLVED_IDS_EVIDENCE not in fields["evidence"]
    decision = gate.decide(_profile(), _facts(fields), today=TODAY)
    assert decision.outcome == "case"
    assert decision.record.get("reason_code") != "subject_unresolved"


async def test_a_failed_lookup_keeps_the_signal_and_names_the_id() -> None:
    reader = _Reader({})
    fields = await _signal(_delivery(code_repo_id=4242), reader)
    assert fields["evidence"]["assets"] == ["4242"]
    assert fields["evidence"][names.UNRESOLVED_IDS_EVIDENCE] == ["code_repo_id:4242"]
    decision = gate.decide(_profile(), _facts(fields), today=TODAY)
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "subject_unresolved"
    assert "source id not resolved: code_repo_id:4242" in decision.reason
    assert decision.record["reason_params"]["unresolved_source_ids"] == 1


async def test_a_raising_reader_never_raises_and_the_answer_is_cached_per_integration() -> None:
    calls: list[str] = []

    async def boom(integration_id: str, path: str) -> Mapping[str, Any] | None:
        calls.append(integration_id)
        raise RuntimeError("Aikido down")

    payload = _delivery(code_repo_id=7)
    fields = listeners.match("aikido", "issue_open_created", payload)[1]  # type: ignore[index]
    await names.enrich(fields, payload, "int-1", read=boom)
    await names.enrich(fields, payload, "int-1", read=boom)
    assert calls == ["int-1"]
    reader = _Reader({"/repositories/code/7": {"full_name": "Org/other"}})
    assert await names.resolve("int-2", "code_repo_id", "7", read=reader) == "Org/other"
    assert await names.resolve("int-2", "code_repo_id", "7", read=reader) == "Org/other"
    assert reader.asked == [("int-2", "/repositories/code/7")]


async def test_a_named_repository_and_a_delivery_with_no_integration_read_nothing() -> None:
    reader = _Reader({"/repositories/code/4242": {"url": "https://github.com/Org/repo"}})
    named = await _signal(_delivery(code_repo_id=4242, code_repo_name="Org/repo"), reader)
    assert named["evidence"]["assets"] == ["Org/repo", "4242"]
    payload = _delivery(code_repo_id=4242)
    fields = listeners.match("aikido", "issue_open_created", payload)[1]  # type: ignore[index]
    await names.enrich(fields, payload, None, read=reader)
    assert reader.asked == []
    assert fields["evidence"][names.UNRESOLVED_IDS_EVIDENCE] == ["code_repo_id:4242"]


async def test_a_container_repository_id_resolves_through_the_container_detail() -> None:
    reader = _Reader({"/containers/55": {"id": 55, "name": "registry.example.com/app"}})
    fields = await _signal(_delivery(container_repo_id=55), reader)
    assert fields["evidence"]["assets"][0] == "registry.example.com/app"
    assert reader.asked == [("int-1", "/containers/55")]


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ({"url": "https://github.com/Org/repo.git"}, "Org/repo"),
        ({"url": "https://gitlab.com/group/sub/proj"}, "group/sub/proj"),
        ({"full_name": "Org/repo", "name": "repo"}, "Org/repo"),
        ({"name": "repo"}, "repo"),
        ({}, ""),
    ],
)
def test_the_repository_name_is_the_code_inventory_s_owner_name(detail: dict[str, Any], expected: str) -> None:
    assert names.repository_name(detail) == expected


async def test_the_resync_replay_resolves_the_same_assets_as_a_live_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    """``providers/aikido/signal_resync.py`` delivers each exported issue through ``note_event`` with its integration."""
    from app.services.ctem.scheduling import signal_resync as resync

    issue = {"id": 99, "type": "open_source", "affected_package": "lodash", "code_repo_id": 4242}
    seen: list[tuple[str, dict[str, Any], str | None]] = []

    async def note(provider: str, event_key: str, payload: dict[str, Any], **kw: Any) -> bool:
        seen.append((event_key, payload, kw.get("integration_id")))
        return True

    class _Integration:
        id = "int-1"
        name = "Aikido"

    class _Resp:
        data = [issue]

    class _Client:
        def __init__(self, _creds: Any) -> None:
            pass

        async def request(self, *_a: Any, **_k: Any) -> tuple[Any, None]:
            return _Resp(), None

    async def integrations(*_a: Any) -> list[Any]:
        return [_Integration()]

    async def token(*_a: Any) -> str:
        return "eu||id||secret"

    monkeypatch.setattr(resync, "visible_integrations", integrations)
    monkeypatch.setattr(resync, "starter_token", token)
    monkeypatch.setattr(aikido_resync, "AikidoClient", _Client)
    await aikido_resync.resync_signals(None, actor_id="admin", windows={"aikido": None}, now=NOW, note=note)
    [(event_key, payload, integration_id)] = seen
    assert event_key == "issue_open_created" and integration_id == "int-1"
    reader = _Reader({"/repositories/code/4242": {"url": "https://github.com/Org/repo"}})
    replayed = await _signal(payload, reader, integration_id)
    live = await _signal(_delivery(code_repo_id=4242, id=99), reader, "int-1")
    assert replayed["evidence"]["assets"] == live["evidence"]["assets"] == ["Org/repo", "4242"]


class _Rows:
    def __init__(self, rows: list[tuple[str, int, int]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, int, int]]:
        return self._rows


class _Db:
    def __init__(self, rows: list[tuple[str, int, int]]) -> None:
        self.rows = rows

    async def execute(self, _query: Any) -> _Rows:
        return _Rows(self.rows)


async def test_a_source_whose_signals_all_park_unresolved_is_a_health_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.health import platform_checks as checks
    from app.services.inventory import sync

    async def no_sync(_db: Any, _now: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(sync, "assets_awaited_since", no_sync)

    async def no_close_out(_db: Any, _check_id: str, _results: Any) -> list[Any]:
        return []

    monkeypatch.setattr(checks, "close_out", no_close_out)
    db: Any = _Db([("aikido", 51, 51), ("github", 40, 3), ("wiz", 4, 4)])
    results = await checks.ctem_source_unresolved(db, NOW)
    by_source = {r.subject["source"]: r for r in results}
    assert by_source["aikido"].failing is True
    assert by_source["aikido"].evidence["values"] == {"source": "aikido", "signals": 51, "unresolved": 51}
    assert by_source["github"].failing is False
    # Fewer than five signals are too few to judge.
    assert by_source["wiz"].failing is False
