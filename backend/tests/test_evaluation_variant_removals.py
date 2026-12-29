"""A variant's removed elements, with no database (dev-docs/evaluation-variants.md, D3, 6.3).

What an agent binds of each removable kind, how a variant's removals overlay a
run's version snapshot (and fail the run when the agent no longer binds the
element), and how a removed list filters what the turn assembles. The built-in
group checks, which read no row, run here; those
that read rows run in ``tests/test_evaluation_variants_postgres.py``; the turn
itself in ``tests/test_agent_chat_evaluation.py``.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.evaluation.overrides import EMPTY_OVERRIDES, OVERRIDE_KEYS, REMOVED_ELEMENT_KEYS, removed_ids, without
from app.services.evaluation.variants.apply import VariantUnavailableError, variant_overrides
from app.services.evaluation.variants.ops import ChangeRefusedError, check_change
from app.services.evaluation.variants.resolve import bound_elements, check_against_agent
from app.services.integration_tools import AgentIntegrationBindings

# Fixed: every xdist worker collects the same test ids.
TOOL = uuid.UUID("5b2e8c41-7d3a-4f6b-9e10-2c4a6d8f0b11")
SERVER = uuid.UUID("8d1f3a62-4c5e-4b7a-a821-6e9b2d4f1c22")
BASE = uuid.UUID("2a7c9e13-6b4d-4e8f-b532-1d3f5a7c9e33")
PEER = uuid.UUID("c4e6a8f2-1b3d-4a5c-8e74-9f0b2d4c6a44")
OPENCTI = uuid.UUID("7f9b1d35-8e2a-4c6b-9d15-3a5c7e9f1b55")


def _agent(**fields) -> SimpleNamespace:
    bound = {
        "id": uuid.uuid4(),
        "skill_ids": [],
        "builtin_tool_ids": ["web", "coordination"],
        "custom_tool_ids": [str(TOOL)],
        "mcp_server_ids": [str(SERVER)],
        "knowledge_base_ids": [str(BASE)],
        "handover_agent_ids": [str(PEER)],
        "integration_bindings": {"opencti": str(OPENCTI), "opencti#2": str(uuid.uuid4())},
        "integration_template_bindings": ["slack"],
    }
    return SimpleNamespace(**{**bound, **fields})


def test_every_removable_kind_has_its_own_override_key():
    assert set(REMOVED_ELEMENT_KEYS.values()) <= OVERRIDE_KEYS
    assert len(set(REMOVED_ELEMENT_KEYS.values())) == len(REMOVED_ELEMENT_KEYS)


@pytest.mark.parametrize(
    ("kind", "bound"),
    [
        ("builtin_tool", {"web", "coordination"}),
        ("custom_tool", {str(TOOL)}),
        ("mcp_server", {str(SERVER)}),
        ("knowledge_base", {str(BASE)}),
        ("handover", {str(PEER)}),
        # A provider bound directly (each of its slots) or as a template.
        ("integration", {"opencti", "slack"}),
    ],
)
def test_what_an_agent_binds_of_each_kind(kind, bound):
    assert bound_elements(_agent(), kind) == bound  # type: ignore[arg-type]


def test_an_agent_binding_nothing_of_a_kind_binds_nothing():
    agent = _agent(builtin_tool_ids=None, integration_bindings=None, integration_template_bindings=None)
    assert bound_elements(agent, "builtin_tool") == bound_elements(agent, "integration") == set()  # type: ignore[arg-type]


def test_a_removed_list_filters_ids_as_text_and_keeps_their_order():
    ids = [uuid.UUID(int=3), "b", uuid.UUID(int=1)]

    assert without(ids, [str(uuid.UUID(int=3))]) == ["b", uuid.UUID(int=1)]
    assert without(ids, None) == ids
    assert without(None, ["b"]) == []
    assert removed_ids(("a", uuid.UUID(int=1))) == {"a", str(uuid.UUID(int=1))}
    assert removed_ids("not-a-list") == removed_ids(None) == frozenset()


def test_outside_evaluation_mode_nothing_is_removed():
    """Chat reads the accessor too, and gets nothing: the agent as configured."""
    assert without(["web"], EMPTY_OVERRIDES.get("removed_builtin_tool_ids")) == ["web"]


def test_a_removed_provider_leaves_the_bindings_with_every_slot_and_its_withheld_entries():
    resolved = AgentIntegrationBindings(
        bindings={"opencti": "a", "opencti#2": "b", "slack": "c"},
        origins={"opencti": "direct", "opencti#2": "direct", "slack": "template"},
        withheld=[{"provider": "opencti", "reason": "x"}, {"provider": "jira", "reason": "y"}],
    )

    kept = resolved.without_providers({"opencti"})

    assert kept.bindings == {"slack": "c"}
    assert kept.origins == {"slack": "template"}
    assert kept.withheld == [{"provider": "jira", "reason": "y"}]
    assert resolved.without_providers(frozenset()) is resolved


class _RowsExist:
    """A session in which every row a removal names still exists."""

    async def scalar(self, *_args, **_kwargs):
        return uuid.uuid4()


async def _applied(changes: list[dict], agent: SimpleNamespace | None = None, **overrides) -> dict[str, object]:
    # A removal reads no version: the database only says its row exists.
    checked = _checked(**vars(agent)) if agent is not None else _checked()
    return await variant_overrides(_RowsExist(), SimpleNamespace(), checked, overrides, {"changes": changes})  # type: ignore[arg-type]


async def test_each_removed_element_joins_its_kind_s_list():
    applied = await _applied(
        [
            {"op": "remove", "target": "builtin_tool:web"},
            {"op": "remove", "target": f"custom_tool:{TOOL}"},
            {"op": "remove", "target": f"mcp_server:{SERVER}"},
            {"op": "remove", "target": f"knowledge_base:{BASE}"},
            {"op": "remove", "target": "integration:slack"},
            {"op": "remove", "target": f"handover:{PEER}"},
        ],
        temperature=0.3,
    )

    assert applied == {
        "temperature": 0.3,
        "removed_builtin_tool_ids": ["web"],
        "removed_custom_tool_ids": [str(TOOL)],
        "removed_mcp_server_ids": [str(SERVER)],
        "removed_knowledge_base_ids": [str(BASE)],
        "removed_integration_providers": ["slack"],
        "removed_handover_agent_ids": [str(PEER)],
    }


async def test_a_removal_joins_the_snapshot_s_list_once():
    applied = await _applied(
        [{"op": "remove", "target": "builtin_tool:web"}],
        removed_builtin_tool_ids=["an-earlier-one", "web"],
    )
    assert applied["removed_builtin_tool_ids"] == ["an-earlier-one", "web"]


@pytest.mark.parametrize(
    ("target", "unbound"),
    [
        ("builtin_tool:web", {"builtin_tool_ids": ["coordination"]}),
        (f"custom_tool:{TOOL}", {"custom_tool_ids": []}),
        (f"mcp_server:{SERVER}", {"mcp_server_ids": None}),
        (f"knowledge_base:{BASE}", {"knowledge_base_ids": []}),
        ("integration:opencti", {"integration_bindings": {}}),
        (f"handover:{PEER}", {"handover_agent_ids": []}),
    ],
)
async def test_a_run_whose_agent_no_longer_binds_the_element_fails_naming_it(target, unbound):
    """Removing what the agent no longer has would measure nothing (D3)."""
    with pytest.raises(VariantUnavailableError, match="no longer binds"):
        await _applied([{"op": "remove", "target": target}], _agent(**unbound))


def _checked(**fields) -> SimpleNamespace:
    """An agent the save checks read: a model turn, no pipeline unless *fields* give one."""
    return _agent(
        **{
            "skip_llm": False,
            "llm_model_source": None,
            "prepare_tool_ref": None,
            "finalize_tool_ref": None,
            "builtin_allowed_tools": None,
            "is_sandbox": False,
            **fields,
        }
    )


async def _check_removal_of(agent: SimpleNamespace, group: str) -> None:
    await check_against_agent(None, agent, [check_change("remove", f"builtin_tool:{group}")])  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["cti", "stix_bundle_validator", "fimi_analytics"])
async def test_a_group_a_builtin_pipeline_step_runs_is_not_removable(tool_name):
    """The step names the group, one of its sub-suites or one of its functions: it runs whatever the model is offered."""
    agent = _checked(builtin_tool_ids=["cti", "web"], finalize_tool_ref={"source": "builtin", "tool_name": tool_name})

    with pytest.raises(ChangeRefusedError, match="pipeline runs built-in tool group 'cti'"):
        await _check_removal_of(agent, "cti")
    await _check_removal_of(agent, "web")


@pytest.mark.asyncio
async def test_a_group_the_turn_adds_back_from_another_is_not_removable(monkeypatch):
    """The check runs the turn's own expansion (``turn_builtin_keys``) over the other groups."""
    from app.services.builtin_tools import presentation

    monkeypatch.setattr(presentation, "DECK_COMPANION_TOOL_IDS", ("template_search", "web"))

    with pytest.raises(ChangeRefusedError, match="adds built-in tool group 'web' back"):
        await _check_removal_of(_checked(builtin_tool_ids=["generate_presentation", "web"]), "web")
    await _check_removal_of(_checked(builtin_tool_ids=["cti", "web"]), "web")


@pytest.mark.asyncio
@pytest.mark.parametrize("sub_suite", ["shared_state", "work_items", "workset"])
async def test_a_sub_suite_the_turn_wires_from_a_group_is_no_target(sub_suite):
    """``coordination`` wires its sub-suites in the turn; the agent binds the group, never them."""
    with pytest.raises(ChangeRefusedError, match=f"does not bind built-in tool group '{sub_suite}'"):
        await _check_removal_of(_checked(builtin_tool_ids=["coordination"]), sub_suite)


@pytest.mark.asyncio
async def test_the_ctem_step_reads_the_bindings_without_a_removed_search_engine(monkeypatch):
    """The step makes the web exploitation check mandatory when a Search engine is bound: not one
    the variant took from the model, which could then not run the search the step asks for."""
    from app.services import agent_chat
    from app.services.builtin_tools import ctem_relevance

    seen: list[bool] = []

    def _build(*, search: bool):
        seen.append(search)
        return [], None

    monkeypatch.setattr(ctem_relevance, "build_ctem_relevance_score_tool", _build)
    agent = _agent(name="Scorer", integration_bindings={"brave_search": ["i1"], "opencti": ["i2"]})
    ref = {"source": "builtin", "tool_name": "ctem_relevance_score"}

    for removed in (frozenset(), {"opencti"}, {"brave_search"}):
        await agent_chat._load_pipeline_tool_unbound(None, ref, "u", agent, removed_providers=removed)  # type: ignore[arg-type]

    assert seen == [True, True, False]


@pytest.mark.asyncio
async def test_a_custom_integration_is_removable_by_its_stored_provider():
    """A custom integration's provider is stored ``custom:<slug>``; only an integration takes the prefix."""
    agent = _checked(integration_bindings={"custom:acme-crm": str(OPENCTI)}, integration_template_bindings=None)

    await check_against_agent(None, agent, [check_change("remove", "integration:custom:acme-crm")])  # type: ignore[arg-type]
    for target in ("integration:custom:", "integration:custom:Acme", "builtin_tool:custom:acme-crm"):
        with pytest.raises(ChangeRefusedError, match="Unknown target"):
            check_change("remove", target)


@pytest.mark.asyncio
async def test_groups_a_variant_removes_together_are_checked_together(monkeypatch):
    """Removing a group the turn would add back from another is accepted when the variant removes that one too."""
    from app.services.builtin_tools import presentation

    monkeypatch.setattr(presentation, "DECK_COMPANION_TOOL_IDS", ("template_search", "web"))
    agent = _checked(builtin_tool_ids=["generate_presentation", "web", "cti"])
    both = [check_change("remove", "builtin_tool:web"), check_change("remove", "builtin_tool:generate_presentation")]

    await check_against_agent(None, agent, both)  # type: ignore[arg-type]
    with pytest.raises(ChangeRefusedError, match="adds built-in tool group 'web' back"):
        await check_against_agent(None, agent, both[:1])  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_package_import_drops_a_removal_that_a_dropped_one_made_unmeasurable(monkeypatch):
    """The deck group is the pipeline's step, so its removal is dropped; ``web``, which it adds back, follows."""
    from app.services.builtin_tools import presentation
    from app.services.evaluation.variants.resolve import applicable_changes

    monkeypatch.setattr(presentation, "DECK_COMPANION_TOOL_IDS", ("template_search", "web"))
    agent = _checked(
        builtin_tool_ids=["generate_presentation", "web"],
        finalize_tool_ref={"source": "builtin", "tool_name": "generate_presentation"},
    )
    web, deck, opencti = (
        check_change("remove", "builtin_tool:web"),
        check_change("remove", "builtin_tool:generate_presentation"),
        check_change("remove", "integration:opencti"),
    )

    kept, dropped = await applicable_changes(None, agent, [web, deck, opencti])  # type: ignore[arg-type]

    assert kept == [opencti]
    assert [change for change, _reason in dropped] == [deck, web]
    assert "adds built-in tool group 'web' back" in dropped[1][1]


def test_a_removed_provider_s_elements_leave_the_scope():
    from app.services.element_scope import scope_without_providers

    scope = {
        "slack:slack_channel": [{"id": "C1"}],
        "github:repository": [{"id": "r"}],
        "custom:acme-crm:account": [{"id": "a"}],
    }

    assert scope_without_providers(scope, {"slack", "custom:acme-crm"}) == {"github:repository": [{"id": "r"}]}
    assert scope_without_providers(scope, ()) is scope


@pytest.mark.asyncio
async def test_the_evaluation_s_prebuilt_integration_tools_leave_a_removed_provider_out(monkeypatch):
    """The evaluation builds its integration tools once per run: without the variant's removed provider."""
    from app.services import evaluation_engine, integration_tools
    from app.services.evaluation.overrides import EvaluationOverrides

    resolved = AgentIntegrationBindings(
        bindings={"opencti": str(OPENCTI), "slack": str(uuid.uuid4())},
        origins={"opencti": "agent", "slack": "agent"},
        withheld=[],
    )
    built: list[set[str]] = []

    async def _build(_db, bindings, **_kwargs):
        built.append(set(bindings))
        return [], None

    monkeypatch.setattr(integration_tools, "resolve_agent_integration_bindings", AsyncMock(return_value=resolved))
    monkeypatch.setattr(integration_tools, "build_integration_tools", _build)
    agent = _agent(name="Analyst", user_id=None, is_company_managed=False, integration_element_bindings=None)

    for removed in ([], ["slack"]):
        overrides = EvaluationOverrides.of({"removed_integration_providers": removed}, evaluation_mode=True)
        await evaluation_engine._build_evaluation_integration_tools(None, agent, None, overrides)  # type: ignore[arg-type]

    assert built == [{"opencti", "slack"}, {"opencti"}]


@pytest.mark.asyncio
async def test_a_run_whose_agent_now_runs_the_removed_element_in_its_pipeline_fails_naming_it():
    """The agent gained, since the launch, a pipeline step running the removed group: removing it would measure nothing."""
    agent = _agent(finalize_tool_ref={"source": "builtin", "tool_name": "web"})

    with pytest.raises(VariantUnavailableError, match="pipeline runs built-in tool group 'web'"):
        await _applied([{"op": "remove", "target": "builtin_tool:web"}], agent)


@pytest.mark.asyncio
async def test_a_run_whose_other_groups_now_add_the_removed_one_back_fails(monkeypatch):
    from app.services.builtin_tools import presentation

    monkeypatch.setattr(presentation, "DECK_COMPANION_TOOL_IDS", ("template_search", "web"))
    agent = _agent(builtin_tool_ids=["generate_presentation", "web"])

    with pytest.raises(VariantUnavailableError, match="adds built-in tool group 'web' back"):
        await _applied([{"op": "remove", "target": "builtin_tool:web"}], agent)
