# SPDX-License-Identifier: Apache-2.0

"""#3193: the purge resync's GitHub route reads only what the integration listens on (its managed
webhooks first, then its recorded installations, then the token's organizations), names its scope
and targets, and marks every replayed delivery as a replay."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.github import signal_resync as github_resync
from app.services.ctem.cases import signal_record, source_events
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signals as ctem_signals
from tests.test_ctem_signal_resync_credentials_3157 import GH, NOW, _github, _Session

ALERT = {"number": 4, "created_at": "2026-11-29T00:00:00Z", "repository": {"id": 9}}
#: A token whose user reaches the organizations A and B.
TOKEN_REACH = {
    "/user/installations": "403 Forbidden",
    "/user/orgs": [{"login": "org-a"}, {"login": "org-b"}],
}


def _hooks(monkeypatch: pytest.MonkeyPatch, hooks: list[dict[str, Any]]) -> Any:
    """The integration records *hooks* in ``managed_webhooks``."""
    integration = SimpleNamespace(id=GH.id, name=GH.name, extra_config_enc="enc")

    async def _reveal(_integ: Any, _field: str) -> dict[str, Any]:
        return {"managed_webhooks": hooks}

    monkeypatch.setattr("app.services.vault.reveal_json_field", _reveal)
    return integration


async def _resync(note: Any = None) -> dict[str, Any]:
    async def _ok(*_a: Any, **_k: Any) -> bool:
        return True

    return await github_resync.resync_signals(
        lambda: _Session(), actor_id="a", windows={"github": None}, now=NOW, note=note or _ok
    )


async def test_an_organization_webhook_reads_that_organization_only(monkeypatch: pytest.MonkeyPatch) -> None:
    integration = _hooks(monkeypatch, [{"hook_id": 1, "repo": "org-a", "org": True, "events": ["dependabot_alert"]}])
    asked = _github(monkeypatch, {**TOKEN_REACH, "/orgs/org-a/dependabot/alerts": [ALERT]}, integration=integration)
    out = await _resync()
    assert out["errors"] == [] and out["read"] == 1
    assert asked == ["/orgs/org-a/dependabot/alerts"]
    assert out["scope"] == github_resync.SCOPE_WEBHOOKS and out["targets"] == ["org-a"]


async def test_a_repository_webhook_reads_that_repository_only(monkeypatch: pytest.MonkeyPatch) -> None:
    integration = _hooks(monkeypatch, [{"hook_id": 2, "repo": "org-a/r1", "org": False, "events": ["push"]}])
    asked = _github(monkeypatch, {**TOKEN_REACH, "/repos/org-a/r1/dependabot/alerts": [ALERT]}, integration=integration)
    out = await _resync()
    assert out["errors"] == [] and out["read"] == 1
    assert asked == ["/repos/org-a/r1/dependabot/alerts"]
    assert out["scope"] == "webhooks" and out["targets"] == ["org-a/r1"]


async def test_webhooks_win_over_recorded_installations(monkeypatch: pytest.MonkeyPatch) -> None:
    integration = _hooks(monkeypatch, [{"hook_id": 1, "repo": "org-a", "org": True}, {"hook_id": 3, "repo": "org-a"}])
    asked = _github(monkeypatch, {"/orgs/org-a/dependabot/alerts": []}, integration=integration)

    async def _recorded(_holder: Any) -> list[str]:
        return ["org-b"]

    monkeypatch.setattr(github_resync, "organizations", _recorded)
    out = await _resync()
    assert asked == ["/orgs/org-a/dependabot/alerts"] and out["targets"] == ["org-a"]


async def test_recorded_installations_come_before_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _github(monkeypatch, {**TOKEN_REACH, "/orgs/zeta/dependabot/alerts": []})

    async def _recorded(_holder: Any) -> list[str]:
        return ["zeta"]

    monkeypatch.setattr(github_resync, "organizations", _recorded)
    out = await _resync()
    assert asked == ["/orgs/zeta/dependabot/alerts"]
    assert out["scope"] == github_resync.SCOPE_INSTALLATIONS and out["targets"] == ["zeta"]


async def test_no_webhook_and_no_installation_falls_back_to_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _github(
        monkeypatch,
        {**TOKEN_REACH, "/orgs/org-a/dependabot/alerts": [], "/orgs/org-b/dependabot/alerts": []},
    )
    out = await _resync()
    assert out["errors"] == []
    assert "/orgs/org-a/dependabot/alerts" in asked and "/orgs/org-b/dependabot/alerts" in asked
    assert out["scope"] == github_resync.SCOPE_TOKEN and out["targets"] == ["org-a", "org-b"]


async def test_an_unreadable_webhook_list_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    integration = SimpleNamespace(id=GH.id, name=GH.name, extra_config_enc="enc")

    async def _broken(*_a: Any) -> Any:
        raise ValueError("vault down")

    monkeypatch.setattr("app.services.vault.reveal_json_field", _broken)
    assert await github_resync.webhook_targets(integration) == []
    assert await github_resync.webhook_targets(SimpleNamespace(extra_config_enc=None)) == []


async def test_a_replayed_delivery_is_marked_a_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    integration = _hooks(monkeypatch, [{"hook_id": 1, "repo": "org-a", "org": True}])
    _github(monkeypatch, {"/orgs/org-a/dependabot/alerts": [ALERT]}, integration=integration)
    seen: list[dict[str, Any]] = []

    async def _note(provider: str, event: str, payload: dict[str, Any], **kw: Any) -> bool:
        seen.append(kw)
        return True

    await _resync(_note)
    assert seen and seen[0]["replay"] is True and seen[0]["integration_id"] == GH.id


async def test_the_recording_point_stamps_the_replay_and_skips_the_delivery_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replay is stamped ``xtm_replay`` and never counts as the integration's last delivery; a live one is not."""
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    stamped: list[str] = []
    recorded: list[dict[str, Any]] = []

    async def _delivery(provider: str, integration_id: str, **_k: Any) -> None:
        stamped.append(integration_id)

    monkeypatch.setattr("app.services.ctem.signals.signal_sources.note_delivery", _delivery)
    row = SimpleNamespace(trigger_path="inside_exposure", source="dependabot_alert", lens="l", subject_kind="k")
    monkeypatch.setattr(
        listeners,
        "match",
        lambda *_a: (row, {"evidence": {}, "external_id": "9:4", "ref": "r", "label": "x"}),
    )

    class _Db:
        async def __aenter__(self) -> _Db:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id="org")

    async def _nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    async def _record(_db: Any, *, signal: Any, **_k: Any) -> Any:
        recorded.append(dict(signal.evidence))
        return SimpleNamespace(id="s"), True

    monkeypatch.setattr("app.services.organizations.get_primary", _primary)
    monkeypatch.setattr("app.services.ctem.signals.signal_sources.cached_exclusions", lambda: None)
    monkeypatch.setattr("app.services.ctem.signals.signal_sources.cached_integration_exclusions", lambda: None)
    monkeypatch.setattr("app.services.ctem.signals.signal_sources.excluded_sources", _nothing)
    monkeypatch.setattr("app.services.ctem.signals.signal_sources.excluded_integrations", _nothing)
    monkeypatch.setattr("app.services.ctem.signals.signal_sources.is_excluded", lambda *_a: False)
    monkeypatch.setattr("app.services.ctem.signals.signal_sources.integration_excluded", lambda *_a: False)
    monkeypatch.setattr(signal_record, "record_signal", _record)

    async def _evaluate(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def _publish(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr("app.services.ctem.cases.signal_admission.evaluate_after_record", _evaluate)
    monkeypatch.setattr("app.services.ctem.cases.case_publish.publish_pending", _publish)
    monkeypatch.setattr("app.services.ctem.core.loop_stream.publish_signal_update", _publish)

    payload = {"action": "reopened", "alert": ALERT, "repository": ALERT["repository"]}
    kw: dict[str, Any] = {"verified": True, "session_factory": lambda: _Db(), "integration_id": "i-1"}
    assert await source_events.note_event("github", "dependabot_alert.reopened", payload, replay=True, **kw)
    assert await source_events.note_event("github", "dependabot_alert.reopened", payload, **kw)
    assert recorded[0][ctem_signals.REPLAY_EVIDENCE] is True
    assert ctem_signals.REPLAY_EVIDENCE not in recorded[1]
    assert recorded[0][ctem_signals.SOURCE_KEY_EVIDENCE] == recorded[1][ctem_signals.SOURCE_KEY_EVIDENCE]
    assert stamped == ["i-1"]


def test_a_live_sighting_drops_the_replay_marker() -> None:
    merged = ctem_signals.merge_evidence({ctem_signals.REPLAY_EVIDENCE: True, "event": "e"}, {"event": "e"})
    assert ctem_signals.REPLAY_EVIDENCE not in merged
