"""list_work_items reads what get_work_item reads for the same agent (#2902).

A CTEM gate item (``ctem:close-without-retest:<case>``) is company-managed,
filed in its company-managed creator's home-fleet workspace and owned by the
loop orchestrator. ``get_work_item`` admits it through the owner-agent tier
(``_owner_agent_clause``, #11900 / #12120) that ``_visible_clause`` adds for an
agent reader; ``list_work_items`` built its own visibility without that tier,
and ``count_work_items`` / ``count_work_items_grouped`` used none of the agent
tiers, so the orchestrator read its gate by id and never listed it.

These tests pin that the list, its total and its grouped counts select
through the owner-agent tier on an agent's read, and that a person's read
(no reader) is unchanged. No database: SQL is compiled and read, sessions
are queued fakes.
"""

import uuid
from typing import Any

import app.services.work_item as wi_service
import pytest
from app.services.company_managed_writes import (CompanyManagedWriter,
                                                 agent_writer)
from sqlalchemy import false, literal_column
from sqlalchemy.dialects import postgresql

CM_AGENT = agent_writer(is_company_managed=True, agent_id=uuid.uuid4())

# The owner-agent tier is swapped for a marker no other tier writes, so its
# presence in a statement is the tier's own.
MARKER = "2902 = 2902"


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> None:
    def _marker(actor: CompanyManagedWriter | None) -> Any:
        if actor is None or actor.agent_id is None:
            return false()
        return literal_column("2902") == literal_column("2902")

    monkeypatch.setattr(wi_service, "_owner_agent_clause", _marker)


class _Result:
    def scalars(self) -> "_Result":
        return self

    def all(self) -> list[Any]:
        return []

    def scalar_one(self) -> int:
        return 0

    def scalar_one_or_none(self) -> None:
        return None


class _Session:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def get(self, _model: object, _ident: object) -> None:
        return None

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result()


def _sqls(session: _Session) -> list[str]:
    pg = postgresql.dialect()  # type: ignore[no-untyped-call]
    return [str(s.compile(dialect=pg)).lower() for s in session.statements]


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> _Session:
    fake = _Session()
    monkeypatch.setattr("app.core.database.async_session", lambda: fake)
    return fake


@pytest.mark.asyncio
@pytest.mark.usefixtures("marked")
async def test_the_agent_listing_selects_through_the_owner_agent_tier(session: _Session) -> None:
    await wi_service.list_work_items(user_id=None, reader=CM_AGENT, correlation_key_prefix="ctem:close-without-retest:")
    assert any(MARKER in sql for sql in _sqls(session))


@pytest.mark.asyncio
@pytest.mark.usefixtures("marked")
async def test_the_agent_total_counts_through_the_owner_agent_tier(session: _Session) -> None:
    assert await wi_service.count_work_items(user_id=None, reader=CM_AGENT, open_only=True) == 0
    assert any(MARKER in sql for sql in _sqls(session))


@pytest.mark.asyncio
@pytest.mark.usefixtures("marked")
async def test_the_agent_grouped_count_reads_through_the_owner_agent_tier(session: _Session) -> None:
    assert await wi_service.count_work_items_grouped(group_by="status", user_id=None, reader=CM_AGENT) == []
    assert any(MARKER in sql for sql in _sqls(session))


@pytest.mark.asyncio
@pytest.mark.usefixtures("marked")
async def test_a_person_listing_and_count_are_unchanged(session: _Session) -> None:
    await wi_service.list_work_items(user_id=None)
    await wi_service.count_work_items(user_id=None)
    await wi_service.count_work_items_grouped(group_by="status", user_id=None)
    assert session.statements
    assert not any(MARKER in sql for sql in _sqls(session))
