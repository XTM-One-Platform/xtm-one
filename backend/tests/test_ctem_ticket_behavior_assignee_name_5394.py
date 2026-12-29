# SPDX-License-Identifier: Apache-2.0

"""The Tickets behaviors list names the default assignee instead of its raw account id (#5394)."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.jira import ticketing as jira_tk
from app.services.ctem.ticketing import ticketing as ct
from app.services.organization.profile import TicketingSync

JIRA_ID = "712020:88dc0129-c403-4e25-9913-2cce069d7d1e"


class _Db:
    def __init__(self, provider: str | None) -> None:
        self.provider = provider

    async def get(self, _model: Any, _id: uuid.UUID) -> Any:
        return SimpleNamespace(provider=self.provider) if self.provider else None


def _session(provider: str | None) -> Any:
    return _Db(provider)


class _Jira(jira_tk.JiraAdapter):
    def __init__(self, users: list[dict[str, str]] | None) -> None:
        self.users = users
        self.calls = 0

    async def assignable_users(self, query: str = "", account_id: str = "") -> list[dict[str, str]] | None:
        self.calls += 1
        return self.users


def _target(assignee: str = JIRA_ID) -> SimpleNamespace:
    return SimpleNamespace(integration=str(uuid.uuid4()), project="ITS", sync=TicketingSync(assignee=assignee))


@pytest.fixture(autouse=True)
def _empty_cache() -> None:
    ct._assignee_names.clear()


def _adapter(monkeypatch: pytest.MonkeyPatch, adapter: Any) -> None:
    async def _for(_db: Any, *, target: Any, repository: str = "") -> Any:
        return adapter

    monkeypatch.setattr(ct, "adapter_for", _for)


async def test_a_jira_account_id_is_named_and_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    jira = _Jira([{"account_id": JIRA_ID, "name": "Ada Lovelace"}])
    _adapter(monkeypatch, jira)
    target = _target()
    assert await ct.assignee_name(_Db("jira"), target) == "Ada Lovelace"
    assert await ct.assignee_name(_Db("jira"), target) == "Ada Lovelace"
    assert jira.calls == 1


async def test_an_unknown_jira_user_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _adapter(monkeypatch, _Jira([]))
    assert await ct.assignee_name(_Db("jira"), _target()) is None


async def test_a_failed_read_is_remembered_briefly(monkeypatch: pytest.MonkeyPatch) -> None:
    jira = _Jira(None)
    _adapter(monkeypatch, jira)
    target = _target()
    assert await ct.assignee_name(_Db("jira"), target) is None
    assert await ct.assignee_name(_Db("jira"), target) is None
    assert jira.calls == 1
    key = next(iter(ct._assignee_names))
    name, read_at, kept_for = ct._assignee_names[key]
    ct._assignee_names[key] = (name, read_at - ct._ASSIGNEE_FAILURE_TTL, kept_for)
    assert await ct.assignee_name(_session("jira"), target) is None
    assert jira.calls == 2


class _SlowJira(jira_tk.JiraAdapter):
    def __init__(self) -> None:
        self.running = 0
        self.peak = 0

    async def assignable_users(self, query: str = "", account_id: str = "") -> list[dict[str, str]] | None:
        self.running += 1
        self.peak = max(self.peak, self.running)
        await asyncio.sleep(0.01)
        self.running -= 1
        return [{"account_id": account_id, "name": f"name of {account_id}"}]


async def test_the_lookups_of_a_list_run_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    jira = _SlowJira()
    _adapter(monkeypatch, jira)
    targets = [_target(f"id-{n}") for n in range(3)]
    assert await ct.assignee_names(_session("jira"), targets) == ["name of id-0", "name of id-1", "name of id-2"]
    assert jira.peak == 3


async def test_a_lookup_that_times_out_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Hung(jira_tk.JiraAdapter):
        def __init__(self) -> None:
            pass

        async def assignable_users(self, query: str = "", account_id: str = "") -> list[dict[str, str]] | None:
            await asyncio.sleep(1)
            return []

    _adapter(monkeypatch, _Hung())
    monkeypatch.setattr(ct, "_ASSIGNEE_LOOKUP_TIMEOUT_S", 0.01)
    assert await ct.assignee_names(_session("jira"), [_target(), _target()]) == [None, None]


async def test_no_credential_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _adapter(monkeypatch, ct.NO_CREDENTIAL)
    assert await ct.assignee_name(_Db("jira"), _target()) is None


async def test_a_github_login_is_its_own_name(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a GitHub login needs no lookup")

    monkeypatch.setattr(ct, "adapter_for", _never)
    assert await ct.assignee_name(_Db("github"), _target("octocat")) == "octocat"


async def test_no_assignee_or_no_integration_answers_none() -> None:
    assert await ct.assignee_name(_Db("jira"), _target("")) is None
    gone = SimpleNamespace(integration="", project="", sync=TicketingSync(assignee=JIRA_ID))
    assert await ct.assignee_name(_Db("jira"), gone) is None
    assert await ct.assignee_name(_Db(None), _target()) is None
