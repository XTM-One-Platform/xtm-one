# SPDX-License-Identifier: Apache-2.0

"""#3196: the purge resync reads the OpenAEV findings with the purge starter's credential, as the
GitHub and Aikido routes do (#3157), never with the integration owner's: on a platform-managed
integration the owner may be the local bootstrap account, which OpenAEV does not know."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.aikido import signal_resync as aikido_resync
from app.integrations.providers.github import signal_resync as github_resync
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.integrations.providers.opencti import signal_resync as opencti_resync
from app.services.ctem.scheduling import signal_resync as resync

IID = "33333333-3333-3333-3333-333333333333"
OWNER = "00000000-0000-0000-0000-00000000000b"
STARTER = "00000000-0000-0000-0000-00000000000a"


class _Result:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalars(self) -> _Result:
        return self

    def first(self) -> Any:
        return self._row


class _Session:
    def __init__(self, row: Any) -> None:
        self._row = row

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def execute(self, _query: Any) -> _Result:
        return _Result(self._row)


def _integration(auth_type: str) -> Any:
    return SimpleNamespace(id=IID, provider="openaev", auth_type=auth_type, user_id=OWNER, name="Lab OpenAEV")


async def _visible(_db: Any, _actor: Any) -> bool:
    return True


@pytest.mark.parametrize("auth_type", ["platform_managed", "api_key"])
async def test_the_connection_is_minted_for_the_purge_starter_never_the_owner(
    monkeypatch: pytest.MonkeyPatch, auth_type: str
) -> None:
    integration = _integration(auth_type)
    asked: list[Any] = []

    async def _credential(_s: Any, integ: Any, provider: str, actor_id: Any) -> tuple[Any, str]:
        asked.append((integ, provider, actor_id))
        return integ, "https://aev.example/||tok-for-starter"

    monkeypatch.setattr("app.api.v1.helpers.integration_visible_filter", _visible)
    monkeypatch.setattr(resync, "starter_credential", _credential)
    found = await openaev_resync.openaev_connection(lambda: _Session(integration), IID, STARTER)
    assert found is not None
    base_url, headers = found
    assert base_url == "https://aev.example"
    assert "tok-for-starter" in str(headers)
    assert asked == [(integration, "openaev", STARTER)]


async def test_no_starter_or_no_visible_integration_is_no_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no token is resolved without a starter and a visible integration")

    monkeypatch.setattr("app.api.v1.helpers.integration_visible_filter", _visible)
    monkeypatch.setattr(resync, "starter_credential", _never)
    assert (
        await openaev_resync.openaev_connection(lambda: _Session(_integration("platform_managed")), IID, None) is None
    )
    assert await openaev_resync.openaev_connection(lambda: _Session(None), IID, STARTER) is None
    assert await openaev_resync.openaev_connection(lambda: _Session(None), "not-a-uuid", STARTER) is None


async def test_the_findings_route_reads_with_the_starter(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _enabled(db: Any, provider: str, kind: str = "") -> list[Any]:
        return [SimpleNamespace(integration_id=IID)]

    async def _excluded(_s: Any) -> bool:
        return False

    async def _names(_s: Any, ids: Any) -> dict[str, str]:
        return {IID: "Lab OpenAEV"}

    seen: list[Any] = []

    async def _connection(_sessions: Any, integration_id: str, actor_id: Any) -> Any:
        seen.append((integration_id, actor_id))
        return "https://aev.example", {}

    class _Resp:
        def json(self) -> Any:
            return {"content": [], "totalPages": 0}

    async def _api(*_a: Any, **_k: Any) -> Any:
        return _Resp(), None

    monkeypatch.setattr(resync, "enabled_sources", _enabled)
    monkeypatch.setattr(openaev_resync, "_openaev_findings_excluded", _excluded)
    monkeypatch.setattr(openaev_resync, "_integration_names", _names)
    monkeypatch.setattr(openaev_resync, "openaev_connection", _connection)
    out = await openaev_resync.resync_signals(lambda: _Session(None), actor_id=STARTER, api=_api)
    assert out["errors"] == []
    assert seen == [(IID, STARTER)]
    monkeypatch.setattr(openaev_resync, "_api", _api)
    found = await resync.preflight(lambda: _Session(None), actor_id=STARTER, skip=["github", "aikido"])
    assert found == {"openaev_findings": "ok"}
    assert seen[-1] == (IID, STARTER)


async def test_the_resync_hands_the_starter_to_the_findings_route(monkeypatch: pytest.MonkeyPatch) -> None:
    got: dict[str, Any] = {}

    async def _ok(sessions: Any, *, windows: Any, **kw: Any) -> dict[str, Any]:
        return {"read": 0, "recorded": 0, "errors": []}

    async def _findings(sessions: Any, *, windows: Any, **kw: Any) -> dict[str, Any]:
        got.update(kw)
        return {"read": 0, "recorded": 0, "errors": []}

    async def _world(sessions: Any, *, windows: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    async def _passes(sessions: Any, **kw: Any) -> dict[str, Any]:
        return {}

    async def _by_path(sessions: Any) -> dict[str, Any]:
        return {}

    for name in (
        "resync_pir",
        "resync_third_party",
    ):
        monkeypatch.setattr(opencti_resync, name, _ok)
    for source in (aikido_resync, github_resync):
        monkeypatch.setattr(source, "resync_signals", _ok)
    monkeypatch.setattr(opencti_resync, "resync_world", _world)
    monkeypatch.setattr(openaev_resync, "resync_signals", _findings)
    monkeypatch.setattr(resync, "resync_passes", _passes)
    monkeypatch.setattr(resync, "by_trigger_path", _by_path)

    async def _progress(key: str, n: int) -> None:
        return None

    await resync.resync(sessions=None, actor_id=STARTER, progress=_progress)  # type: ignore[arg-type]
    assert got.get("actor_id") == STARTER
