# SPDX-License-Identifier: Apache-2.0

"""#3040: several integrations of one provider feed one signal source; each delivery is attributed to its integration,
the same alert seen by two integrations stays one signal, and an integration taken off the source alone stops."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.aikido import signal_resync as aikido_resync
from app.services import ctem_signal_listeners as listeners
from app.services import ctem_signal_resync as resync
from app.services import ctem_signal_sources as sources
from app.services import ctem_signals
from app.services.organization.profile import SignalSourcesSettings

ORG_A = str(uuid.uuid4())
ORG_B = str(uuid.uuid4())
ORG_C = str(uuid.uuid4())


def _dependabot() -> dict[str, Any]:
    from tests.test_ctem_signals import _dependabot as delivery

    return delivery("created")


def test_the_evidence_keeps_every_integration_that_saw_the_signal() -> None:
    first = ctem_signals.merge_evidence(None, {"a": 1, ctem_signals.INTEGRATION_EVIDENCE: ORG_A})
    assert first[ctem_signals.INTEGRATION_EVIDENCE] == ORG_A
    assert ctem_signals.INTEGRATIONS_EVIDENCE not in first
    second = ctem_signals.merge_evidence(first, {"a": 2, ctem_signals.INTEGRATION_EVIDENCE: ORG_B})
    assert second[ctem_signals.INTEGRATION_EVIDENCE] == ORG_B
    assert second[ctem_signals.INTEGRATIONS_EVIDENCE] == [ORG_A, ORG_B]
    # The same integration again, or a sighting naming none, keeps the list as it is.
    again = ctem_signals.merge_evidence(second, {"a": 3, ctem_signals.INTEGRATION_EVIDENCE: ORG_A})
    assert again[ctem_signals.INTEGRATIONS_EVIDENCE] == [ORG_A, ORG_B]
    unnamed = ctem_signals.merge_evidence(again, {"a": 4})
    assert unnamed[ctem_signals.INTEGRATIONS_EVIDENCE] == [ORG_A, ORG_B]


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    recorded: list[dict[str, Any]] = []

    class _Db:
        async def __aenter__(self) -> _Db:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

        async def commit(self) -> None:
            return None

    async def _primary(_db: object) -> SimpleNamespace:
        return SimpleNamespace(id="org")

    async def _no_exclusions(_db: object, _org: object) -> dict[str, set[tuple[str, ...]]]:
        return {}

    async def _by_integration(_db: object, _org: object) -> dict[str, set[str]]:
        return sources.parse_excluded_integrations(
            SimpleNamespace(signal_sources=SignalSourcesSettings(excluded_integrations={"github:listener": [ORG_C]}))
        )

    async def _record(_db: object, **kw: Any) -> tuple[SimpleNamespace, bool]:
        recorded.append(kw)
        return SimpleNamespace(), True

    async def _stamp(*_a: Any, **_k: Any) -> bool:
        return True

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    import app.core.database as database
    import app.services.ctem_case_loop as case_loop
    import app.services.ctem_loop_stream as loop_stream
    import app.services.ctem_scope_gate_store as gate_store
    import app.services.organizations as organizations

    monkeypatch.setattr(database, "async_session", lambda: _Db())
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(sources, "excluded_sources", _no_exclusions)
    monkeypatch.setattr(sources, "excluded_integrations", _by_integration)
    monkeypatch.setattr(sources, "note_delivery", _stamp)
    monkeypatch.setattr(ctem_signals, "record_signal", _record)
    monkeypatch.setattr(gate_store, "evaluate_after_record", _nothing)
    monkeypatch.setattr(case_loop, "publish_pending", _nothing)
    monkeypatch.setattr(loop_stream, "publish_signal_update", _nothing)
    sources.forget_exclusions()
    yield recorded
    sources.forget_exclusions()


async def test_each_integration_of_a_source_records_its_own_deliveries(recorder: list[dict[str, Any]]) -> None:
    for integration in (ORG_A, ORG_B):
        assert await listeners.note_event(
            "github", "dependabot_alert.created", _dependabot(), verified=True, integration_id=integration
        )
    attributed = [r["signal"].evidence[ctem_signals.INTEGRATION_EVIDENCE] for r in recorder]
    assert attributed == [ORG_A, ORG_B]
    # Both name the same alert: one dedupe key, so the store keeps one signal and adds a sighting.
    keys = {ctem_signals.normalize(r["signal"]).dedupe_key for r in recorder}
    assert len(keys) == 1


async def test_an_integration_taken_off_the_source_stops_alone(recorder: list[dict[str, Any]]) -> None:
    assert not await listeners.note_event(
        "github", "dependabot_alert.created", _dependabot(), verified=True, integration_id=ORG_C
    )
    assert await listeners.note_event(
        "github", "dependabot_alert.created", _dependabot(), verified=True, integration_id=ORG_A
    )
    assert [r["signal"].evidence[ctem_signals.INTEGRATION_EVIDENCE] for r in recorder] == [ORG_A]


async def test_the_aikido_resync_attributes_each_integrations_issues(monkeypatch: pytest.MonkeyPatch) -> None:
    integrations = [SimpleNamespace(id=ORG_A, name="Aikido one"), SimpleNamespace(id=ORG_B, name="Aikido two")]

    async def _integrations(*_a: Any) -> list[Any]:
        return integrations

    async def _token(_s: Any, integration: Any, *_a: Any) -> str:
        return f"token-{integration.id}"

    class _Client:
        def __init__(self, token: Any) -> None:
            self.token = token

        async def request(self, *_a: Any, **_k: Any) -> tuple[Any, None]:
            return SimpleNamespace(data=[{"id": 1, "first_detected_at": "2026-11-29T00:00:00Z"}]), None

    import app.integrations.providers.aikido._client as aikido_client

    monkeypatch.setattr(resync, "visible_integrations", _integrations)
    monkeypatch.setattr(resync, "starter_token", _token)
    monkeypatch.setattr(aikido_client, "AikidoClient", _Client)
    monkeypatch.setattr(aikido_client, "parse_aikido_token", lambda t: t)
    seen: list[str | None] = []

    async def _note(provider: str, event: str, payload: dict[str, Any], **kw: Any) -> bool:
        seen.append(kw.get("integration_id"))
        return True

    out = await aikido_resync.resync_signals(lambda: None, windows={"aikido": None}, note=_note)
    assert seen == [ORG_A, ORG_B]
    assert out["recorded"] == 2
