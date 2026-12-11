"""A run acting for an administrator reads the items filed in any live workspace (#4947).

A company-managed assignment run acts with no person, so the workspace tier of
the administrator it acts for never applied to it: ``get_ctem_case`` listed a
remediation gate in ``pending_decisions`` (an organization scope) while
``get_work_item`` on that gate answered "not found or not accessible", the gate
being filed in the coordination workspace of a fleet the reading agent is not
in.

These tests pin:

* the new read tier: every live workspace, only for a company-managed agent
  whose run acts for an administrator; nothing for a non-admin run, a person,
  a personal agent or a writer without an agent;
* ``get_work_item`` and ``list_work_items`` select through it on an agent read;
* writes keep their rules: ``_writable_clause`` does not carry it;
* the ``get_work_item`` tool tells an existing item outside the readable
  workspaces from an id that does not exist.

No database: SQL is compiled and read, sessions are queued fakes.
"""

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

import app.services.work_item as wi_service
from app.models.work_item import WorkItem
from app.services.builtin_tools import build_work_item_tools
from app.services.company_managed_writes import agent_writer, person_writer
from app.tools.base import ToolCall

AGENT = uuid.uuid4()
CM_AGENT = agent_writer(is_company_managed=True, agent_id=AGENT)
CM_ADMIN_RUN = agent_writer(is_company_managed=True, agent_id=AGENT, acting_admin=True)


def _sql(clause) -> str:
    return str(select(WorkItem.id).where(clause).compile(dialect=postgresql.dialect())).lower()


# -- The tier itself --------------------------------------------------------


def test_the_tier_reads_every_live_workspace_for_an_admin_acting_run():
    sql = _sql(wi_service._acting_admin_read_clause(CM_ADMIN_RUN))
    assert "work_items.workspace_id is not null" in sql
    assert "work_items.workspace_id in (select workspaces.id" in sql
    assert "workspaces.is_archived is false" in sql


@pytest.mark.parametrize(
    "actor",
    [
        None,
        CM_AGENT,  # a company-managed run acting for a non-admin
        person_writer(is_admin=True),  # a person on the REST API: no agent
        agent_writer(is_company_managed=False, agent_id=uuid.uuid4(), acting_admin=True),  # personal agent
        agent_writer(is_company_managed=True, acting_admin=True),  # no acting agent
    ],
)
def test_nobody_else_gets_the_tier(actor):
    assert _sql(wi_service._acting_admin_read_clause(actor)).endswith("where false")


# The tier is swapped for a marker no other tier writes, so presence and
# absence are the tier's own.
MARKER = "4947 = 4947"


@pytest.fixture
def marked(monkeypatch):
    from sqlalchemy import false, literal_column

    def _marker(actor):
        if actor is None or actor.agent_id is None or not actor.acting_admin:
            return false()
        return literal_column("4947") == literal_column("4947")

    monkeypatch.setattr(wi_service, "_acting_admin_read_clause", _marker)


def test_the_admin_acting_read_carries_the_tier(marked):
    assert MARKER in _sql(wi_service._visible_clause(None, [], CM_ADMIN_RUN))


def test_a_non_admin_run_and_a_person_read_do_not(marked):
    assert MARKER not in _sql(wi_service._visible_clause(None, [], CM_AGENT))
    assert MARKER not in _sql(wi_service._visible_clause(uuid.uuid4(), []))


def test_writes_keep_their_rules(marked):
    assert MARKER not in _sql(wi_service._writable_clause(None, [], CM_ADMIN_RUN))
    assert MARKER not in _sql(wi_service._writable_clause(uuid.uuid4(), [], CM_ADMIN_RUN))


# -- The reads select through it --------------------------------------------


class _Result:
    def __init__(self, rows=None, one=None):
        self._rows, self._one = rows or [], one

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._one


class _Session:
    def __init__(self, results):
        self._results = list(results)
        self.statements: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, _model, _ident):
        return None

    async def execute(self, statement):
        self.statements.append(statement)
        return self._results.pop(0) if self._results else _Result()


def _statement_sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect())).lower()


@pytest.mark.asyncio
async def test_get_work_item_of_an_admin_acting_run_selects_every_live_workspace(monkeypatch, marked):
    session = _Session([_Result(one=None)])
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    assert await wi_service.get_work_item(str(uuid.uuid4()), user_id=None, reader=CM_ADMIN_RUN) is None
    assert MARKER in _statement_sql(session.statements[0])


@pytest.mark.asyncio
async def test_list_work_items_of_an_admin_acting_run_selects_every_live_workspace(monkeypatch, marked):
    session = _Session([_Result(rows=[])])
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    rows = await wi_service.list_work_items(user_id=None, reader=CM_ADMIN_RUN, correlation_key="ctem:remediation:c1")
    assert rows == []
    assert any(MARKER in _statement_sql(s) for s in session.statements)


@pytest.mark.asyncio
async def test_list_work_items_of_a_non_admin_run_does_not(monkeypatch, marked):
    session = _Session([_Result(rows=[])])
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    await wi_service.list_work_items(user_id=None, reader=CM_AGENT, correlation_key="ctem:remediation:c1")
    assert not any(MARKER in _statement_sql(s) for s in session.statements)


@pytest.mark.asyncio
async def test_work_item_exists_reads_the_id_alone(monkeypatch):
    wid = uuid.uuid4()
    session = _Session([_Result(one=wid), _Result(one=None)])
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    assert await wi_service.work_item_exists(str(wid)) is True
    assert await wi_service.work_item_exists(str(uuid.uuid4())) is False
    assert await wi_service.work_item_exists("not-an-id") is False
    sql = _statement_sql(session.statements[0])
    assert sql.startswith("select work_items.id") and "work_items.workspace_id" not in sql


# -- The get_work_item tool's wording -----------------------------------------


async def _call(executor, name: str, **arguments):
    return await executor.execute_tool(ToolCall(id=str(uuid.uuid4()), name=name, arguments=arguments))


def _tools(**kwargs):
    return build_work_item_tools(SimpleNamespace(), str(uuid.uuid4()), str(uuid.uuid4()), **kwargs)


_ADMIN_RUN_TOOLS = {"company_managed_agent": True, "acting_admin": True}


@pytest.mark.asyncio
async def test_an_existing_item_outside_the_readable_workspaces_is_named_so(monkeypatch):
    item_id = str(uuid.uuid4())

    async def _get(work_item_id, *, user_id, reader=None):
        return None

    async def _exists(work_item_id):
        return work_item_id == item_id

    monkeypatch.setattr(wi_service, "get_work_item", _get)
    monkeypatch.setattr(wi_service, "work_item_exists", _exists)
    _defs, executor = _tools(**_ADMIN_RUN_TOOLS)
    result = await _call(executor, "get_work_item", work_item_id=item_id)
    assert "outside your readable workspaces" in result.content
    assert "not found" not in result.content


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # a personal agent or a person's chat
        {"company_managed_agent": True},  # a company-managed run acting for a non-admin
        {"acting_admin": True},  # a personal agent acting for an admin
    ],
)
@pytest.mark.asyncio
async def test_no_other_reader_learns_that_an_unreadable_id_exists(monkeypatch, kwargs):
    """No existence oracle: another person's item reads as not found (merge group of #4956)."""
    item_id = str(uuid.uuid4())
    probed: list[str] = []

    async def _get(work_item_id, *, user_id, reader=None):
        return None

    async def _exists(work_item_id):
        probed.append(work_item_id)
        return True

    monkeypatch.setattr(wi_service, "get_work_item", _get)
    monkeypatch.setattr(wi_service, "work_item_exists", _exists)
    _defs, executor = _tools(**kwargs)
    result = await _call(executor, "get_work_item", work_item_id=item_id)
    assert f"Work item `{item_id}` not found or not accessible." in result.content
    assert "outside your readable workspaces" not in result.content
    assert probed == []


@pytest.mark.asyncio
async def test_a_missing_id_is_still_not_found(monkeypatch):
    async def _get(work_item_id, *, user_id, reader=None):
        return None

    async def _exists(work_item_id):
        return False

    monkeypatch.setattr(wi_service, "get_work_item", _get)
    monkeypatch.setattr(wi_service, "work_item_exists", _exists)
    _defs, executor = _tools(**_ADMIN_RUN_TOOLS)
    missing = str(uuid.uuid4())
    result = await _call(executor, "get_work_item", work_item_id=missing)
    assert f"Work item `{missing}` not found or not accessible." in result.content
