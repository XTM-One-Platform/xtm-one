"""End to end: an evaluation never runs an agent with an integration its
acting user may not use, the rule a chat turn follows.

The rows live in a throwaway schema on one connection: the guard's
visibility filter and the lending check run in PostgreSQL. The tool build
itself is captured, so no provider is reached.
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.group import Group, GroupMember
from app.models.integration import Integration
from app.models.integration_user_credential import IntegrationUserCredential
from app.models.relay import RelayGroup
from app.models.user import User
from app.services import agent_chat, evaluation_engine, integration_tools, scheduled_work_item_runner
from app.tools.base import CallableToolExecutor, ToolDefinition

pytestmark = pytest.mark.integration

_OWNER = uuid.uuid4()
#: An admin who can see the agent, not its owner's personal integrations.
_COLLEAGUE = uuid.uuid4()
_GROUP = uuid.uuid4()
_PERSONAL = uuid.uuid4()  # the owner's GitHub, withheld from the agent's audience
_LENT = uuid.uuid4()  # the owner's Jira, lent through the agent


def _database_url() -> str:
    return os.environ.get("DATABASE_URL", "postgresql+asyncpg://copilot:copilot@localhost:5432/copilot").strip()


@pytest.fixture
async def session():
    schema = f"agent_bindings_{uuid.uuid4().hex[:10]}"
    engine = create_async_engine(_database_url())
    try:
        async with engine.connect() as probe:
            await probe.execute(text("SELECT 1"))
    except Exception as exc:
        await engine.dispose()
        pytest.skip(f"Cannot connect to PostgreSQL: {exc}")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text(f'SET search_path TO "{schema}"'))
            for table in (
                User.__table__,
                Group.__table__,
                GroupMember.__table__,
                RelayGroup.__table__,
                Integration.__table__,
                IntegrationUserCredential.__table__,
            ):
                await conn.run_sync(lambda c, t=table: t.create(c))
            db = AsyncSession(bind=conn)
            for user_id, role in ((_OWNER, "user"), (_COLLEAGUE, "admin")):
                db.add(
                    User(
                        id=user_id,
                        email=f"{user_id}@example.com",
                        full_name="u",
                        hashed_password="x",
                        role=role,
                    )
                )
            db.add(Group(id=_GROUP, name=f"agents-{_GROUP}"))
            await db.flush()
            db.add(GroupMember(group_id=_GROUP, user_id=_COLLEAGUE))
            for integration_id, provider in ((_PERSONAL, "github"), (_LENT, "jira")):
                db.add(
                    Integration(
                        id=integration_id,
                        provider=provider,
                        name=f"owner {provider}",
                        status="connected",
                        auth_type="api_key",
                        access_token_enc="enc",
                        user_id=_OWNER,
                    )
                )
            await db.flush()
            try:
                yield db
            finally:
                await db.close()
                await conn.rollback()
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
                await conn.commit()
    finally:
        await engine.dispose()


def _shared_agent() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Shared agent",
        user_id=_OWNER,
        is_company_managed=False,
        shared_group_ids=[str(_GROUP)],
        integration_bindings={"github": [str(_PERSONAL)], "jira": [str(_LENT)]},
        integration_template_bindings=[],
        integration_withholding={"integration_ids": [str(_PERSONAL)]},
        integration_allowed_tools={},
    )


@pytest.fixture
def built(monkeypatch) -> dict:
    """The bindings the evaluation's tools are built from."""
    captured: dict = {}

    async def build(_db, bindings, *, context=None, channel_bot_mode=False):
        captured["bindings"] = dict(bindings)
        definitions = [ToolDefinition(name=f"{p}_search", description="", source=f"integration:{p}") for p in bindings]
        return definitions, CallableToolExecutor()

    monkeypatch.setattr(integration_tools, "build_integration_tools", build)
    return captured


async def test_a_colleague_s_evaluation_never_gets_the_owner_s_personal_integration(session, built):
    evaluation = SimpleNamespace(id=uuid.uuid4(), user_id=_COLLEAGUE)

    bundle = await evaluation_engine._build_evaluation_integration_tools(session, _shared_agent(), evaluation)

    # The lent integration stays bound, as in chat; the personal one is withheld.
    assert built["bindings"] == {"jira": str(_LENT)}
    assert bundle is not None
    assert bundle.acting_user_id == str(_COLLEAGUE)


async def test_the_colleague_s_turn_says_what_it_withheld(session):
    resolved = await integration_tools.resolve_agent_integration_bindings(session, _shared_agent(), str(_COLLEAGUE))

    assert resolved.bindings == {"jira": str(_LENT)}
    assert [entry.get("provider") for entry in resolved.withheld] == ["github"]
    # An integration the person cannot see is named by its provider only.
    assert "owner github" not in repr(resolved.withheld)


async def test_the_owner_s_own_evaluation_keeps_every_binding(session, built):
    evaluation = SimpleNamespace(id=uuid.uuid4(), user_id=_OWNER)

    await evaluation_engine._build_evaluation_integration_tools(session, _shared_agent(), evaluation)

    assert built["bindings"] == {"github": str(_PERSONAL), "jira": str(_LENT)}


async def test_the_colleague_s_own_integration_of_the_provider_never_replaces_it(session, built):
    """Two paths only (#4672): the withheld direct binding is dropped and said,
    never swapped for the colleague's own integration of the provider."""
    own = Integration(
        id=uuid.uuid4(),
        provider="github",
        name="colleague github",
        status="connected",
        auth_type="api_key",
        access_token_enc="enc",
        user_id=_COLLEAGUE,
    )
    session.add(own)
    await session.flush()
    evaluation = SimpleNamespace(id=uuid.uuid4(), user_id=_COLLEAGUE)

    await evaluation_engine._build_evaluation_integration_tools(session, _shared_agent(), evaluation)

    assert built["bindings"] == {"jira": str(_LENT)}


async def test_a_turn_refuses_a_bundle_holding_what_its_resolution_withheld(session):
    resolved = await integration_tools.resolve_agent_integration_bindings(session, _shared_agent(), str(_COLLEAGUE))
    owner_built = evaluation_engine.IntegrationToolsBundle(
        [], "executor", bindings={"github": str(_PERSONAL), "jira": str(_LENT)}, acting_user_id=str(_COLLEAGUE)
    )

    refusal = integration_tools.prebuilt_tools_refusal(
        owner_built, agent=_shared_agent(), acting_user_id=str(_COLLEAGUE), effective_bindings=resolved.bindings
    )

    assert refusal is not None


# --- The pipeline tool ref's pinned integration ---------------------------------


def _ref(provider: str, integration_id: uuid.UUID) -> dict:
    return {
        "source": "integration",
        "provider": provider,
        "integration_id": str(integration_id),
        "tool_name": f"{provider}_search",
    }


def _unshared_agent() -> SimpleNamespace:
    """The same agent shared with nobody: the colleague reaches it as an admin only."""
    agent = _shared_agent()
    agent.shared_group_ids = []
    return agent


async def test_an_admin_the_agent_is_not_shared_with_never_runs_the_owner_s_pinned_integration(session, built):
    loaded = await agent_chat._load_pipeline_tool_standalone(
        session, _ref("github", _PERSONAL), str(_COLLEAGUE), _unshared_agent()
    )

    # Withheld (#683): dropped, nothing of the colleague's replaces it.
    assert loaded is None
    assert "bindings" not in built


@pytest.mark.parametrize(
    ("provider", "pinned", "acting"),
    [("jira", _LENT, _COLLEAGUE), ("github", _PERSONAL, _OWNER)],
    ids=["lent-to-the-colleague", "the-owner-s-own-run"],
)
async def test_a_pinned_integration_the_person_may_use_stays(session, built, provider, pinned, acting):
    await agent_chat._load_pipeline_tool_standalone(session, _ref(provider, pinned), str(acting), _shared_agent())

    assert built["bindings"] == {provider: [str(pinned)]}


async def test_a_withheld_pin_is_not_loaded_for_someone_the_agent_is_shared_with(session, built):
    loaded = await agent_chat._load_pipeline_tool_standalone(
        session, _ref("github", _PERSONAL), str(_COLLEAGUE), _shared_agent()
    )

    # The colleague has no GitHub of their own to fall back on.
    assert loaded is None
    assert "bindings" not in built


# --- Sharing lends by default ------------------------------------------------------


def _lending_agent() -> SimpleNamespace:
    """The same agent, its owner withholding nothing."""
    agent = _shared_agent()
    agent.integration_withholding = None
    return agent


async def test_a_shared_agent_lends_its_owner_s_integrations_by_default(session, built):
    resolved = await integration_tools.resolve_agent_integration_bindings(session, _lending_agent(), str(_COLLEAGUE))

    assert resolved.bindings == {"github": str(_PERSONAL), "jira": str(_LENT)}
    assert resolved.withheld == []


async def test_a_colleague_s_chat_selection_keeps_what_the_agent_lends_by_default(session):
    from app.services.integration_credentials import lent_integration_ids, resolve_session_integration_bindings

    agent = _lending_agent()
    picked = await resolve_session_integration_bindings(
        session,
        _COLLEAGUE,
        [str(_PERSONAL), str(_LENT)],
        lent_ids=lent_integration_ids(agent),
        lent_owner_id=_OWNER,
    )

    assert picked == {"github": [str(_PERSONAL)], "jira": [str(_LENT)]}


async def test_a_colleague_s_chat_selection_drops_a_withheld_integration(session):
    from app.services.integration_credentials import lent_integration_ids, resolve_session_integration_bindings

    agent = _shared_agent()
    picked = await resolve_session_integration_bindings(
        session,
        _COLLEAGUE,
        [str(_PERSONAL), str(_LENT)],
        lent_ids=lent_integration_ids(agent),
        lent_owner_id=_OWNER,
    )

    assert picked == {"jira": [str(_LENT)]}


async def test_a_run_for_a_colleague_drops_what_the_owner_withholds(session):
    from app.services.integration_credentials import drop_withheld_bindings

    effective = {"github": str(_PERSONAL), "jira": str(_LENT)}
    origins = dict.fromkeys(effective, "agent_binding_inherited")
    withheld: list[dict] = []

    await drop_withheld_bindings(
        session, _shared_agent(), effective, origins, acting_user_id=_COLLEAGUE, withheld=withheld
    )

    assert effective == {"jira": str(_LENT)}
    assert [entry["provider"] for entry in withheld] == ["github"]


async def test_a_run_for_a_colleague_keeps_a_withheld_integration_shared_with_them(session):
    from app.services.integration_credentials import drop_withheld_bindings

    row = await session.get(Integration, _PERSONAL)
    row.shared_user_ids = [str(_COLLEAGUE)]
    await session.flush()
    effective = {"github": str(_PERSONAL)}

    await drop_withheld_bindings(session, _shared_agent(), effective, acting_user_id=_COLLEAGUE)

    assert effective == {"github": str(_PERSONAL)}


@pytest.mark.parametrize("acting", [_OWNER, None], ids=["the-owner", "no-person"])
async def test_the_owner_s_own_run_keeps_what_it_withholds(session, acting):
    from app.services.integration_credentials import drop_withheld_bindings

    effective = {"github": str(_PERSONAL), "jira": str(_LENT)}

    await drop_withheld_bindings(session, _shared_agent(), effective, acting_user_id=acting)

    assert effective == {"github": str(_PERSONAL), "jira": str(_LENT)}


async def test_the_chat_picker_is_told_only_what_the_agent_lends_the_viewer(session):
    from app.services.integration_credentials import lent_integrations_for

    # GitHub withheld, Jira lent; a per-user row and a colleague-visible row are not lent rows.
    lent = await lent_integrations_for(session, _shared_agent(), _COLLEAGUE)
    assert lent == [{"id": str(_LENT), "provider": "jira"}]
    # Nothing for the owner, whose own integrations are listed already.
    assert await lent_integrations_for(session, _shared_agent(), _OWNER) == []
    # One the viewer already sees is theirs, not lent.
    row = await session.get(Integration, _LENT)
    row.shared_user_ids = [str(_COLLEAGUE)]
    await session.flush()
    assert await lent_integrations_for(session, _shared_agent(), _COLLEAGUE) == []


async def test_an_admin_the_agent_is_not_shared_with_runs_its_direct_bindings_as_bound(session):
    """An administrator who reaches the agent without its share (an
    evaluation, a handover) runs it as configured: its direct bindings are
    used as bound (two paths only, #4672); the chat picker still lists
    nothing as lent to them."""
    from app.services.integration_credentials import lent_integrations_for

    agent = _unshared_agent()
    agent.integration_withholding = None
    resolved = await integration_tools.resolve_agent_integration_bindings(session, agent, str(_COLLEAGUE))

    assert resolved.bindings == {"github": str(_PERSONAL), "jira": str(_LENT)}
    assert await lent_integrations_for(session, agent, _COLLEAGUE) == []


async def test_a_turn_handed_down_by_a_run_with_no_person_drops_only_what_is_withheld(session):
    """A Platform Health run consulting someone's agent: not that owner's own
    run, so what the owner withholds does not reach it; every other direct
    binding is used as bound."""
    agent = _shared_agent()

    as_owner = await integration_tools.resolve_agent_integration_bindings(session, agent, None)
    for_no_one = await integration_tools.resolve_agent_integration_bindings(session, agent, None, for_no_one=True)

    assert as_owner.bindings == {"github": str(_PERSONAL), "jira": str(_LENT)}
    assert for_no_one.bindings == {"jira": str(_LENT)}
    assert [entry["provider"] for entry in for_no_one.withheld] == ["github"]


async def test_a_turn_handed_down_by_a_run_with_no_person_resolves_company_wide_integrations(session):
    """A template binding resolves to the company-managed integration of its
    provider; a withheld direct binding is dropped and never replaced by one."""
    company_github, company_opencti = uuid.uuid4(), uuid.uuid4()
    for integration_id, provider in ((company_github, "github"), (company_opencti, "opencti")):
        session.add(
            Integration(
                id=integration_id,
                provider=provider,
                name=f"company {provider}",
                status="connected",
                auth_type="api_key",
                access_token_enc="enc",
                user_id=_OWNER,
                is_company_managed=True,
            )
        )
    await session.flush()
    agent = _shared_agent()
    agent.integration_template_bindings = ["opencti"]

    resolved = await integration_tools.resolve_agent_integration_bindings(session, agent, None, for_no_one=True)

    assert resolved.bindings == {"jira": str(_LENT), "opencti": str(company_opencti)}
    assert [entry["provider"] for entry in resolved.withheld] == ["github"]


# --- Assignment runs and their activation check ---------------------------------


def _assignment(bindings=None) -> SimpleNamespace:
    return SimpleNamespace(name="Nightly", integration_bindings=bindings)


async def test_a_colleague_s_run_resolves_what_its_activation_check_builds(session):
    from app.services.assignment_engine import resolve_run_integration_bindings

    bindings, origins, withheld = await resolve_run_integration_bindings(
        session, agent=_shared_agent(), assignment=_assignment(), effective_user_id=_COLLEAGUE
    )

    assert bindings == {"jira": str(_LENT)}
    assert origins == {"jira": "agent_binding_inherited"}
    assert [entry["provider"] for entry in withheld] == ["github"]


async def test_the_owner_s_run_resolves_every_binding(session):
    from app.services.assignment_engine import resolve_run_integration_bindings

    bindings, _origins, withheld = await resolve_run_integration_bindings(
        session, agent=_shared_agent(), assignment=_assignment(), effective_user_id=_OWNER
    )

    assert bindings == {"github": str(_PERSONAL), "jira": str(_LENT)}
    assert withheld == []


@pytest.mark.parametrize("still_bound", [True, False])
async def test_an_assignment_s_own_binding_of_a_withheld_integration_is_dropped_for_a_colleague(session, still_bound):
    from app.services.assignment_engine import resolve_run_integration_bindings

    agent = _shared_agent()
    if not still_bound:
        agent.integration_bindings = {"jira": [str(_LENT)]}
    assignment = _assignment({"github": [str(_PERSONAL)], "jira": [str(_LENT)]})

    bindings, origins, withheld = await resolve_run_integration_bindings(
        session, agent=agent, assignment=assignment, effective_user_id=_COLLEAGUE
    )
    assert bindings == {"jira": str(_LENT)}
    assert origins == {"jira": "assignment_binding_override"}
    assert [entry["provider"] for entry in withheld] == ["github"]

    # A scheduled run acts as the agent's owner: it keeps both.
    bindings, _origins, withheld = await resolve_run_integration_bindings(
        session, agent=agent, assignment=assignment, effective_user_id=_OWNER
    )
    assert bindings == {"github": str(_PERSONAL), "jira": str(_LENT)}
    assert withheld == []


async def test_an_assignment_keeps_an_integration_merely_unbound_from_the_agent(session):
    from app.services.assignment_engine import resolve_run_integration_bindings

    agent = _shared_agent()
    agent.integration_bindings = {}
    agent.integration_withholding = None

    bindings, _origins, withheld = await resolve_run_integration_bindings(
        session, agent=agent, assignment=_assignment({"jira": [str(_LENT)]}), effective_user_id=_COLLEAGUE
    )

    assert bindings == {"jira": str(_LENT)}
    assert withheld == []


async def test_a_run_resolves_the_colleague_s_own_template_integration(session):
    from app.services.assignment_engine import resolve_run_integration_bindings

    own = Integration(
        id=uuid.uuid4(),
        provider="slack",
        name="colleague slack",
        status="connected",
        auth_type="api_key",
        access_token_enc="enc",
        user_id=_COLLEAGUE,
    )
    session.add(own)
    await session.flush()
    agent = _shared_agent()
    agent.integration_template_bindings = ["slack"]

    bindings, _origins, _withheld = await resolve_run_integration_bindings(
        session, agent=agent, assignment=_assignment(), effective_user_id=_COLLEAGUE
    )

    assert bindings == {"jira": str(_LENT), "slack": str(own.id)}


async def test_a_colleague_s_run_left_with_no_binding_still_says_what_it_goes_without(session):
    from app.services.assignment_engine import (
        _report_skipped_integration_bindings,
        resolve_run_integration_bindings,
    )
    from app.tools.base import CompositeToolExecutor

    agent = _shared_agent()
    agent.integration_bindings = {"github": [str(_PERSONAL)]}  # its only binding, withheld
    bindings, _origins, withheld = await resolve_run_integration_bindings(
        session, agent=agent, assignment=_assignment(), effective_user_id=_COLLEAGUE
    )
    assert bindings == {}

    composite = CompositeToolExecutor()
    notice, prompt = _report_skipped_integration_bindings(composite, withheld, "markdown", "persona")

    assert "github" in notice and "not lent to the person the run acts for" in notice
    assert "github" in prompt
    assert composite.withheld_integrations


# --- Scheduled work items ----------------------------------------------------------


async def test_a_member_s_scheduled_work_item_keeps_what_the_agent_lends(session, built):
    agent = _shared_agent()
    agent.channel_config = None
    agent.custom_tool_ids = []
    agent.tool_deny_list = []

    await scheduled_work_item_runner.resolve_exact_toolset(session, agent, str(_COLLEAGUE))

    assert built["bindings"] == {"jira": str(_LENT)}
