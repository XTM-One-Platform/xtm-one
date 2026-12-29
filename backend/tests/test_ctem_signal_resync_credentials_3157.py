# SPDX-License-Identifier: Apache-2.0

"""#3157: the purge resync reads GitHub organizations through the token, names the credential a
route used in its error, checks the credentials before the delete, retries a failed route on a
resume and counts a resume's progress over every route."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.github import signal_resync as github_resync
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.services.ctem.scheduling import signal_purge as purge
from app.services.ctem.scheduling import signal_resync as resync

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
GH = SimpleNamespace(id="11111111-1111-1111-1111-111111111111", name="Corp GitHub", extra_config_enc=None)


class _Resp:
    def __init__(self, body: Any) -> None:
        self._body = body
        self.links: dict[str, Any] = {}

    def json(self) -> Any:
        return self._body


class _Client:
    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


def _github(monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any], integration: Any = GH) -> list[str]:
    """One visible GitHub integration whose holder has a token; GitHub answers *answers* by path."""
    asked: list[str] = []

    async def _integrations(*_a: Any) -> list[Any]:
        return [integration]

    async def _credential(_s: Any, integ: Any, provider: str, actor_id: Any) -> tuple[Any, str]:
        return integ, "tok"

    async def _request(client: Any, method: str, url: str, provider: str, action: str, **kw: Any) -> Any:
        path = url.split("api.github.com", 1)[-1].split("?", 1)[0]
        asked.append(path)
        answer = answers.get(path)
        if isinstance(answer, str):
            return None, answer
        if answer is None:
            return None, "404 Not Found"
        return _Resp(answer), None

    import app.core.egress as egress
    import app.integrations.providers.github._common as gh_common

    monkeypatch.setattr(resync, "visible_integrations", _integrations)
    monkeypatch.setattr(resync, "starter_credential", _credential)
    monkeypatch.setattr(gh_common, "safe_request", _request)
    monkeypatch.setattr(egress, "egress_client", lambda **_k: _Client())
    return asked


async def test_no_recorded_installation_reads_the_organizations_the_token_reaches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alert = {"number": 4, "created_at": "2026-11-29T00:00:00Z", "repository": {"id": 9}}
    asked = _github(
        monkeypatch,
        {
            "/user/installations": {
                "installations": [
                    {"id": 1, "account": {"login": "alice", "type": "User"}},
                    {"id": 2, "account": {"login": "corp", "type": "Organization"}},
                ]
            },
            "/orgs/corp/dependabot/alerts": [alert],
        },
    )
    seen: list[dict[str, Any]] = []

    async def _note(provider: str, event: str, payload: dict[str, Any], **kw: Any) -> bool:
        seen.append(payload)
        return True

    out = await github_resync.resync_signals(
        lambda: _Session(), actor_id="a", windows={"github": None}, now=NOW, note=_note
    )
    assert out["errors"] == []
    assert out["read"] == 1 and out["recorded"] == 1
    assert "/orgs/corp/dependabot/alerts" in asked and "/orgs/alice/dependabot/alerts" not in asked
    assert seen[0]["alert"]["number"] == 4


async def test_a_token_outside_a_github_app_reads_its_organizations(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _github(
        monkeypatch,
        {
            "/user/installations": "403 Forbidden",
            "/user/orgs": [{"login": "corp"}],
            "/orgs/corp/dependabot/alerts": [],
        },
    )

    async def _note(*_a: Any, **_k: Any) -> bool:
        return True

    out = await github_resync.resync_signals(
        lambda: _Session(), actor_id="a", windows={"github": None}, now=NOW, note=_note
    )
    assert out["errors"] == []
    assert asked == ["/user/installations", "/user/orgs", "/orgs/corp/dependabot/alerts"]


async def test_a_token_that_reaches_no_organization_is_one_error_naming_the_integration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _github(monkeypatch, {"/user/installations": {"installations": []}, "/user/orgs": []})
    out = await github_resync.resync_signals(lambda: _Session(), actor_id="a", windows={"github": None}, now=NOW)
    (error,) = out["errors"]
    assert error.startswith("GitHub Corp GitHub: ")
    assert "token reaches no organization" in error and "the purge starter's credential" in error
    assert "GET /user/installations and GET /user/orgs" in error


async def test_a_recorded_installation_is_read_without_asking_github(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _github(monkeypatch, {"/orgs/zeta/dependabot/alerts": []})

    async def _recorded(_holder: Any) -> list[str]:
        return ["zeta"]

    monkeypatch.setattr(github_resync, "organizations", _recorded)
    out = await github_resync.resync_signals(lambda: _Session(), actor_id="a", windows={"github": None}, now=NOW)
    assert out["errors"] == [] and asked == ["/orgs/zeta/dependabot/alerts"]


async def test_an_integration_named_after_its_provider_is_named_once(monkeypatch: pytest.MonkeyPatch) -> None:
    plain = SimpleNamespace(id=GH.id, name="GitHub", extra_config_enc=None)
    _github(monkeypatch, {"/user/installations": {"installations": []}, "/user/orgs": []}, integration=plain)
    out = await github_resync.resync_signals(lambda: _Session(), actor_id="a", windows={"github": None}, now=NOW)
    assert out["errors"][0].startswith("GitHub: ") and "GitHub GitHub" not in out["errors"][0]


async def test_a_per_user_holder_reads_its_own_account_installations(monkeypatch: pytest.MonkeyPatch) -> None:
    holder = SimpleNamespace(is_user_credential=True, extra_config_enc="enc")
    monkeypatch.setattr(
        "app.services.integration_user_credentials.account_extra",
        lambda _h: {"installations": [{"account_login": "mine", "account_type": "Organization"}]},
    )

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the row's column is not read for a person's credential")

    monkeypatch.setattr("app.services.vault.reveal_json_field", _never)
    assert await github_resync.organizations(holder) == ["mine"]


async def test_the_credential_is_the_holder_agents_use(monkeypatch: pytest.MonkeyPatch) -> None:
    own = SimpleNamespace(id="cred-1", is_user_credential=True)
    got: dict[str, Any] = {}

    async def _resolve(db: Any, integration: Any, acting: Any, **_k: Any) -> Any:
        return own

    async def _get_token(db: Any, integration_id: str, provider: str, **kw: Any) -> str:
        got.update(kw)
        return "own-token"

    monkeypatch.setattr("app.services.integration_user_credentials.resolve_token_holder", _resolve)
    monkeypatch.setattr("app.services.integration_tools._get_token", _get_token)
    holder, token = await resync.starter_credential(lambda: _Session(), GH, "github", "admin")
    assert holder is own and token == "own-token" and got["integ"] is own


def _openaev(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _enabled(db: Any, provider: str, kind: str = "") -> list[Any]:
        return [SimpleNamespace(integration_id="22222222-2222-2222-2222-222222222222")]

    async def _excluded(_s: Any) -> bool:
        return False

    async def _names(_s: Any, ids: Any) -> dict[str, str]:
        return {"22222222-2222-2222-2222-222222222222": "Lab OpenAEV"}

    monkeypatch.setattr(resync, "enabled_sources", _enabled)
    monkeypatch.setattr(openaev_resync, "_openaev_findings_excluded", _excluded)
    monkeypatch.setattr(openaev_resync, "_integration_names", _names)


async def test_a_refused_owner_token_names_the_integration_and_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    _openaev(monkeypatch)

    async def _connect(_iid: str) -> Any:
        return "https://aev.example", {}

    async def _api(*_a: Any, **_k: Any) -> Any:
        return None, "Error: OpenAEV authentication failed — the token may be expired or revoked."

    out = await openaev_resync.resync_signals(lambda: _Session(), now=NOW, connect=_connect, api=_api)
    (error,) = out["errors"]
    assert error.startswith("OpenAEV Lab OpenAEV: ") and "the purge starter's credential" in error
    # #3196: a platform-managed integration has nothing to re-authorize.
    assert "re-authorize" not in error and "integration owner" not in error


async def test_the_preflight_names_each_route_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _openaev(monkeypatch)
    _github(monkeypatch, {"/user/installations": {"installations": []}, "/user/orgs": []})

    async def _no_aikido(_s: Any, provider: str, actor_id: Any) -> list[Any]:
        return [GH] if provider == "github" else []

    monkeypatch.setattr(resync, "visible_integrations", _no_aikido)

    async def _connection(_s: Any, _iid: str, _actor: Any) -> Any:
        return "https://aev.example", {}

    async def _api(*_a: Any, **_k: Any) -> Any:
        return None, "OpenAEV refused the request (401 Unauthorized)"

    monkeypatch.setattr(openaev_resync, "openaev_connection", _connection)
    monkeypatch.setattr(openaev_resync, "_api", _api)
    found = await resync.preflight(lambda: _Session(), actor_id="a")
    assert set(found) == {"github", "openaev_findings"}
    assert "token reaches no organization" in found["github"]
    assert "the purge starter's credential" in found["openaev_findings"]
    assert await resync.preflight(lambda: _Session(), actor_id="a", skip=["github", "openaev_findings"]) == {}


def _ended_job(routes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    status = purge.new_status("j", SimpleNamespace(id="a"), resync=True)
    status["steps"]["purge"]["state"] = "done"
    status["steps"]["resync"]["state"] = "done"
    status["steps"]["resync"]["counts"]["paths"] = {key: found.get("recorded", 0) for key, found in routes.items()}
    status["steps"]["resync"]["counts"]["routes"] = routes
    status["state"] = "done"
    return status


def test_a_route_that_failed_and_recorded_nothing_is_resumed() -> None:
    routes = {key: {"read": 1, "recorded": 1, "errors": []} for key in resync.route_keys()}
    routes["github"] = {"read": 0, "recorded": 0, "errors": ["GitHub: no credential"]}
    routes["openaev_findings"] = {"read": 0, "recorded": 0, "errors": ["OpenAEV x: refused"]}
    left, why = purge.resumable(_ended_job(routes))
    assert left == ["github", "openaev_findings"], why
    # A route that recorded something despite an error is not read again.
    routes["github"] = {"read": 5, "recorded": 3, "errors": ["GitHub corp: slow"]}
    left, _ = purge.resumable(_ended_job(routes))
    assert left == ["openaev_findings"]
    clean = {key: {"read": 1, "recorded": 1, "errors": []} for key in resync.route_keys()}
    assert purge.resumable(_ended_job(clean))[0] == []


def test_a_resume_counts_what_its_finished_routes_read_and_its_eta_from_its_own_routes() -> None:
    status = purge.new_status("j", SimpleNamespace(id="a"), resync=True)
    tracker = purge.ResyncProgress(status, done=9, read=1809)
    progress = status["steps"]["resync"]["counts"]["progress"]
    assert progress["read"] >= 1809 and progress["read_this_run"] == 0
    assert progress["eta_seconds"] is None
    tracker.route_done()
    progress = status["steps"]["resync"]["counts"]["progress"]
    assert progress["routes_done"] == 10 and progress["eta_seconds"] is not None
