# SPDX-License-Identifier: Apache-2.0

"""The Tickets behaviors list names the default assignee instead of its raw account id (#5394)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_ticketing as ct
from app.services.organization.profile import TicketingSync

JIRA_ID = "712020:88dc0129-c403-4e25-9913-2cce069d7d1e"


class _Db:
    def __init__(self, provider: str | None) -> None:
        self.provider = provider

    async def get(self, _model: Any, _id: uuid.UUID) -> Any:
        return SimpleNamespace(provider=self.provider) if self.provider else None


class _Jira(ct.JiraAdapter):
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


async def test_a_failed_read_answers_none_and_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    jira = _Jira(None)
    _adapter(monkeypatch, jira)
    target = _target()
    assert await ct.assignee_name(_Db("jira"), target) is None
    assert await ct.assignee_name(_Db("jira"), target) is None
    assert jira.calls == 2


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
