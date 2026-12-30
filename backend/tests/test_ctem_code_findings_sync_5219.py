# SPDX-License-Identifier: Apache-2.0

"""#5219: the GitHub and GitLab findings readers run per integration, with no repository sync configured."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.github.code_findings import GITHUB
from app.integrations.providers.gitlab.code_findings import GITLAB
from app.services import exposure_findings as ef
from app.services import integration_tools as it
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.sources import code_findings as ccf
from app.services.ctem.sources import code_findings_sync as sync
from app.services.inventory.connectors import code

ORG = uuid.uuid4()
IID = "9f0c0000-0000-4000-8000-000000000001"


class _Db:
    def __init__(self) -> None:
        self.commits = 0

    async def get(self, _model: Any, ident: Any) -> Any:
        return SimpleNamespace(id=ident, user_id=None)

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"runs": [], "recorded": []}

    async def _connected(_db: Any, providers: Any) -> dict[str, set[str]]:
        return {p: {IID} for p in providers}

    async def _none(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {}

    async def _states(_db: Any) -> dict[str, bool]:
        return {}

    async def _token(*_a: Any, **_k: Any) -> str:
        return "https://gitlab.acme.io||glpat-x"

    async def _run(_db: Any, iid: str, provider: str, status: dict[str, Any]) -> None:
        seen["runs"].append((iid, provider, status))

    async def _record(_db: Any, findings: Any, **kw: Any) -> dict[str, Any]:
        seen["recorded"].append((findings, kw))
        return {"recorded": 1, "closed": 0, "layer_written": sum(len(v) for v in findings.values())}

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _none)
    monkeypatch.setattr(ef, "intake_states", _states)
    monkeypatch.setattr(ef, "record_run", _run)
    monkeypatch.setattr(it, "_get_token", _token)
    monkeypatch.setattr(ccf, "record_findings", _record)
    return seen


@pytest.mark.asyncio
async def test_gitlab_findings_are_recorded_per_integration_with_their_software(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str, str]] = []

    async def _reader(source: str, token: str, api: str) -> code.CodeFindingsRead:
        calls.append((source, token, api))
        return code.CodeFindingsRead(findings={"77": [{"external_id": "77:9001"}]}, software={"77": [{"product": "x"}]})

    monkeypatch.setitem(sync.READER, "read", _reader)
    counts = await sync.sync_provider(_Db(), "gitlab", ORG)  # type: ignore[arg-type]
    assert counts == {"recorded": 1, "closed": 0, "failed": 0}
    assert calls == [("gitlab", "glpat-x", "https://gitlab.acme.io/api/v4")]
    findings, kw = wired["recorded"][0]
    assert findings == {"77": [{"external_id": "77:9001"}]}
    assert kw["spec"] is GITLAB and kw["integration_id"] == IID and kw["layer_committed"]
    assert kw["software"] == {"77": [{"product": "x"}]}
    ((iid, provider, status),) = wired["runs"]
    assert (iid, provider) == (IID, "gitlab") and status["read"] == 1 and status["written"] == 1


@pytest.mark.asyncio
async def test_a_refused_read_is_the_run_error_and_records_nothing(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _reader(_s: str, _t: str, _a: str) -> code.CodeFindingsRead:
        return code.CodeFindingsRead(error="HTTP 403")

    monkeypatch.setitem(sync.READER, "read", _reader)
    counts = await sync.sync_provider(_Db(), "github", ORG)  # type: ignore[arg-type]
    assert counts["failed"] == 1 and wired["recorded"] == []
    assert wired["runs"][0][2]["error"] == "HTTP 403"


@pytest.mark.asyncio
async def test_unread_repositories_are_said_on_the_run(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    async def _reader(_s: str, _t: str, _a: str) -> code.CodeFindingsRead:
        return code.CodeFindingsRead(findings={"acme/api": []}, unread={"acme/web": "dependabot: HTTP 403"})

    monkeypatch.setitem(sync.READER, "read", _reader)
    await sync.sync_provider(_Db(), "github", ORG)  # type: ignore[arg-type]
    _findings, kw = wired["recorded"][0]
    assert kw["spec"] is GITHUB and kw["software"] is None
    assert "1 repository(ies)" in wired["runs"][0][2]["error"]


@pytest.mark.asyncio
async def test_no_database_connection_is_held_during_the_read(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#7318: the read lasts minutes; it held a connection for 345 s."""

    class _Held(_Db):
        held = True

        def in_transaction(self) -> bool:
            return self.held

        async def commit(self) -> None:
            self.held = False

    db = _Held()

    async def _reader(_s: str, _t: str, _a: str) -> code.CodeFindingsRead:
        assert not db.held
        return code.CodeFindingsRead(findings={"acme/api": []})

    monkeypatch.setitem(sync.READER, "read", _reader)
    await sync.sync_provider(db, "github", ORG)  # type: ignore[arg-type]
    assert wired["recorded"]


def test_unread_error_is_empty_when_everything_was_read() -> None:
    assert sync.unread_error({}) == ""


@pytest.mark.asyncio
async def test_the_pass_never_runs_on_copilot(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True), raising=False)
    assert await sync.scheduled_pass() == []
